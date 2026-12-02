"""Private installer control state; never stores business or platform secrets.

Not the conversations database. SQLite provides local crash durability and
cross-process exclusion before PostgreSQL has been provisioned.
"""
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
import time
import uuid
from .network_policy import validate_origin

from .storage import _checked_directory


class InstallConflict(ValueError):
    pass


PHASES = ('queued', 'preflight', 'provision', 'migrate', 'initialize', 'health')
PLAN_KEYS = {'instance_id', 'release_digest', 'storage', 'storage_identity', 'database_mode', 'database_connection', 'public_url'}


def _plan(value):
    if not isinstance(value, dict) or set(value) - PLAN_KEYS:
        raise ValueError('安装计划包含未知字段；秘密必须使用部署密钥存储。')
    if not isinstance(value.get('instance_id'), str) or not re.fullmatch('[A-Za-z0-9._-]{1,100}', value['instance_id']):
        raise ValueError('目标实例标识无效。')
    if 'release_digest' in value and (not isinstance(value['release_digest'], str) or not re.fullmatch('[a-f0-9]{64}', value['release_digest'])):
        raise ValueError('发行物摘要无效。')
    if 'database_mode' in value and value['database_mode'] not in ('managed', 'external', 'provisioned'):
        raise ValueError('数据库部署方式无效。')
    if 'database_connection' in value and (not isinstance(value['database_connection'], str) or not re.fullmatch('[A-Za-z0-9_-]{1,80}', value['database_connection'])):
        raise ValueError('数据库连接标识无效。')
    if 'storage' in value:
        targets = value['storage']
        if (not isinstance(targets, dict) or set(targets) - {'program', 'database', 'media', 'temporary', 'backup'}
                or any(not isinstance(v, str) or not re.fullmatch('[A-Za-z0-9_-]{1,80}', v) for v in targets.values())):
            raise ValueError('存储选择必须引用允许的目标标识。')
    if 'public_url' in value:
        validate_origin(value['public_url'])
    def check(item, depth=0):
        if depth > 5:
            raise ValueError('安装计划过于复杂。')
        if isinstance(item, dict):
            for key, child in item.items():
                if not isinstance(key, str) or any(word in key.lower() for word in ('password', 'secret', 'token', 'credential')):
                    raise ValueError('安装计划不能保存秘密。')
                check(child, depth + 1)
        elif not isinstance(item, (str, int, bool, type(None))):
            raise ValueError('安装计划字段类型无效。')
    check(value)
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    if len(encoded.encode()) > 16384:
        raise ValueError('安装计划过大。')
    return encoded


class InstallStore:
    def __init__(self, root):
        self.root = Path(root)
        if not self.root.is_absolute():
            raise ValueError('安装状态目录必须是绝对路径。')
        _checked_directory(self.root.parent)
        self.root.mkdir(mode=0o700, exist_ok=True)
        _checked_directory(self.root)
        if self.root.stat().st_mode & 0o077 and __import__('os').name == 'posix':
            raise ValueError('安装状态目录必须仅部署身份可访问。')
        self.path = self.root / 'install.sqlite3'
        if self.path.is_symlink():
            raise ValueError('安装状态文件不能是链接。')
        with self._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS operation (
                id TEXT PRIMARY KEY, request_key TEXT NOT NULL UNIQUE,
                fingerprint TEXT NOT NULL, plan TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('queued','running','needs_recovery','succeeded','failed')),
                phase TEXT NOT NULL, epoch INTEGER NOT NULL DEFAULT 0,
                lease_hash TEXT, updated_at REAL NOT NULL, error_code TEXT NOT NULL DEFAULT '')''')
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_install ON operation((1)) WHERE status IN ('queued','running','needs_recovery')")
            db.execute('CREATE TABLE IF NOT EXISTS private_parameter (operation_id TEXT PRIMARY KEY, sealed BLOB NOT NULL, fingerprint TEXT NOT NULL)')
            db.execute('''CREATE TABLE IF NOT EXISTS execution_resource (
                operation_id TEXT NOT NULL,epoch INTEGER NOT NULL,resource_key TEXT NOT NULL,
                kind TEXT NOT NULL,contract TEXT NOT NULL,fingerprint TEXT NOT NULL,observed TEXT,
                created_at REAL NOT NULL,updated_at REAL NOT NULL,
                PRIMARY KEY(operation_id,epoch,resource_key))''')

    @contextmanager
    def _write(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA synchronous=FULL')
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _public(row):
        if row is None:
            raise InstallConflict('安装操作不存在。')
        value = {key: row[key] for key in ('id', 'status', 'phase', 'epoch', 'updated_at', 'error_code')}
        value['plan'] = json.loads(row['plan'])
        return value

    def get(self, operation_id):
        with self._write() as db:
            return self._public(db.execute('SELECT * FROM operation WHERE id=?', (operation_id,)).fetchone())

    def by_request_key(self, request_key):
        """Recover a possibly accepted request without retaining its password."""
        if not isinstance(request_key,str) or not re.fullmatch('[A-Za-z0-9_-]{1,100}',request_key):
            raise ValueError('安装请求标识无效。')
        with self._write() as db:
            row=db.execute('SELECT * FROM operation WHERE request_key=?',(request_key,)).fetchone()
            return self._public(row) if row else None

    def completed(self):
        """Persistent initialization receipt, not a current service-health claim."""
        with self._write() as db:
            row = db.execute("SELECT * FROM operation WHERE status='succeeded' ORDER BY updated_at DESC,id LIMIT 1").fetchone()
            return self._public(row) if row else None

    def active(self):
        """Return the original pending installation; never offer another draft."""
        with self._write() as db:
            row=db.execute("SELECT * FROM operation WHERE status IN ('queued','running','needs_recovery') ORDER BY updated_at DESC,id LIMIT 1").fetchone()
            return self._public(row) if row else None

    def create(self, request_key, plan, *, sealed_parameters=None, private_fingerprint=None):
        if not isinstance(request_key, str) or not re.fullmatch('[A-Za-z0-9_-]{1,100}', request_key):
            raise ValueError('安装请求标识无效。')
        body = _plan(plan)
        digest = hashlib.sha256(body.encode()).hexdigest()
        if ((sealed_parameters is None) != (private_fingerprint is None)
                or (sealed_parameters is not None and (not isinstance(sealed_parameters, bytes) or len(sealed_parameters) > 32768
                    or not isinstance(private_fingerprint, str) or not re.fullmatch('[a-f0-9]{64}', private_fingerprint)))):
            raise ValueError('私有安装参数无效。')
        with self._write() as db:
            row = db.execute('SELECT * FROM operation WHERE request_key=?', (request_key,)).fetchone()
            if row:
                if row['fingerprint'] != digest:
                    raise InstallConflict('请求标识已用于不同安装计划。')
                private = db.execute('SELECT fingerprint FROM private_parameter WHERE operation_id=?', (row['id'],)).fetchone()
                if (private['fingerprint'] if private else None) != private_fingerprint:
                    raise InstallConflict('重复请求的私有配置不同。')
                return self._public(row)
            if db.execute("SELECT 1 FROM operation WHERE status='succeeded' LIMIT 1").fetchone():
                raise InstallConflict('此实例已安装，不能再次初始化；请使用明确的维护或升级操作。')
            if (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='maintenance_operation'").fetchone()
                    and db.execute("SELECT 1 FROM maintenance_operation WHERE state!='succeeded' LIMIT 1").fetchone()):
                raise InstallConflict('备份或恢复正在执行，不能同时安装。')
            identity = str(uuid.uuid4())
            try:
                db.execute("INSERT INTO operation(id,request_key,fingerprint,plan,status,phase,updated_at) VALUES(?,?,?,?,'queued','queued',?)",
                           (identity, request_key, digest, body, time.time()))
            except sqlite3.IntegrityError as error:
                raise InstallConflict('另一个安装仍在执行或等待恢复。') from error
            if sealed_parameters is not None:
                db.execute('INSERT INTO private_parameter VALUES(?,?,?)', (identity, sealed_parameters, private_fingerprint))
            return self._public(db.execute('SELECT * FROM operation WHERE id=?', (identity,)).fetchone())

    def next_queued(self):
        with self._write() as db:
            row = db.execute("SELECT * FROM operation WHERE status='queued' ORDER BY updated_at LIMIT 1").fetchone()
            return self._public(row) if row else None

    def interrupt_running(self):
        """Agent startup only, while holding its exclusive OS lease.

        Does not retry old Docker jobs or assume migrations stopped. Explicit
        recovery must reconcile them before any further installation is allowed.
        """
        with self._write() as db:
            cursor = db.execute("UPDATE operation SET status='needs_recovery',epoch=epoch+1,lease_hash=NULL,error_code='agent_interrupted',updated_at=? WHERE status='running'", (time.time(),))
            return cursor.rowcount

    def fail_queued(self, operation_id):
        with self._write() as db:
            db.execute("UPDATE operation SET status='needs_recovery',epoch=epoch+1,lease_hash=NULL,error_code='preparation_failed',updated_at=? WHERE id=? AND status='queued'", (time.time(), operation_id))

    def private_parameters(self, operation_id):
        row = self.private_parameter_record(operation_id)
        return row['sealed'], row['request_key']

    def private_parameter_record(self, operation_id):
        """Deployment-side only; do not expose through RPC or public status."""
        with self._write() as db:
            row = db.execute('SELECT p.sealed,p.fingerprint,o.request_key FROM private_parameter p JOIN operation o ON o.id=p.operation_id WHERE o.id=?', (operation_id,)).fetchone()
            if row is None:
                raise InstallConflict('安装私有参数不可用。')
            return {'sealed': bytes(row['sealed']), 'request_key': row['request_key'], 'fingerprint': row['fingerprint']}

    def claim(self, operation_id):
        token = secrets.token_urlsafe(32)
        with self._write() as db:
            row = db.execute('SELECT * FROM operation WHERE id=?', (operation_id,)).fetchone()
            if row is None or row['status'] != 'queued':
                raise InstallConflict('安装已被领取或需要核对恢复。')
            epoch = row['epoch'] + 1
            db.execute("UPDATE operation SET status='running',epoch=?,lease_hash=?,updated_at=? WHERE id=?",
                       (epoch, hashlib.sha256(token.encode()).hexdigest(), time.time(), operation_id))
        return token, epoch

    def resume_ticket(self,operation_id):
        """Private worker routing only; a queued recovery must never use fresh provision."""
        with self._write() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='recovery_execution'").fetchone():
                return None
            row=db.execute('''SELECT e.*,q.plan_hash,q.private_hash,q.sealed_hash,q.operation_id AS review_operation,
                q.epoch AS review_epoch,q.target_epoch AS review_target,q.finished_at,q.state AS review_state,
                o.status,o.epoch AS current_epoch,
                o.fingerprint,p.fingerprint AS current_private_hash,p.sealed
                FROM recovery_execution e JOIN recovery_review q ON q.id=e.review_id
                JOIN operation o ON o.id=e.operation_id JOIN private_parameter p ON p.operation_id=o.id
                WHERE e.operation_id=? AND e.state='queued' ORDER BY e.target_epoch DESC LIMIT 1''',[operation_id]).fetchone()
            if row is None or row['status'] not in ('queued','running'):return None
            expected_epoch=row['current_epoch']+(1 if row['status']=='queued' else 0)
            if (row['review_operation']!=operation_id or row['review_epoch']!=row['root_epoch']
                    or row['review_target']!=row['target_epoch'] or row['finished_at'] is None or row['review_state']!='confirmed'
                    or row['target_epoch']!=expected_epoch or row['plan_hash']!=row['fingerprint']
                    or row['private_hash']!=row['current_private_hash']
                    or row['sealed_hash']!=hashlib.sha256(bytes(row['sealed'])).hexdigest()):
                raise InstallConflict('恢复队列与原任务、代次或私有参数不匹配。')
            return {'receipt':row['receipt'],'operation_id':operation_id,'root_epoch':row['root_epoch'],
                    'database_epoch':row['database_epoch'],'target_epoch':row['target_epoch'],'snapshot_digest':row['snapshot_hash']}

    def execution_current(self,operation_id,token,epoch):
        with self._write() as db:
            return self._execution_current(db,operation_id,token,epoch)

    @staticmethod
    def _execution_current(db,operation_id,token,epoch):
        if not isinstance(token,str) or type(epoch) is not int:return False
        row=db.execute('SELECT status,epoch,lease_hash FROM operation WHERE id=?',(operation_id,)).fetchone()
        return bool(row and row['status']=='running' and row['epoch']==epoch
                    and secrets.compare_digest(row['lease_hash'] or '',hashlib.sha256(token.encode()).hexdigest()))

    def resources(self,operation_id):
        with self._write() as db:
            if db.execute('SELECT 1 FROM operation WHERE id=?',(operation_id,)).fetchone() is None:
                raise InstallConflict('安装操作不存在。')
            rows=db.execute('SELECT * FROM execution_resource WHERE operation_id=? ORDER BY epoch,created_at,resource_key',(operation_id,)).fetchall()
            values=[]
            for row in rows:
                if hashlib.sha256(row['contract'].encode()).hexdigest()!=row['fingerprint']:
                    raise InstallConflict('安装资源记录损坏，未接管资源。')
                values.append({'key':row['resource_key'],'kind':row['kind'],'epoch':row['epoch'],
                    'contract':json.loads(row['contract']),'observed':json.loads(row['observed']) if row['observed'] else None})
            return values

    def _update(self, operation_id, token, epoch, *, phase=None, error_code=None):
        with self._write() as db:
            row = db.execute('SELECT * FROM operation WHERE id=?', (operation_id,)).fetchone()
            if (row is None or row['status'] != 'running' or row['epoch'] != epoch
                    or not secrets.compare_digest(row['lease_hash'] or '', hashlib.sha256(token.encode()).hexdigest())):
                raise InstallConflict('安装执行身份已失效。')
            if phase is not None:
                current, target = PHASES.index(row['phase']), PHASES.index(phase)
                if target not in (current, current + 1):
                    raise InstallConflict('不能跳过或倒退安装步骤。')
                db.execute('UPDATE operation SET phase=?,updated_at=? WHERE id=?', (phase, time.time(), operation_id))
            else:
                db.execute("UPDATE operation SET status='needs_recovery',lease_hash=NULL,error_code=?,updated_at=? WHERE id=?",
                           (error_code, time.time(), operation_id))

    def advance(self, operation_id, token, epoch, phase):
        if phase not in PHASES:
            raise ValueError('未知安装步骤。')
        self._update(operation_id, token, epoch, phase=phase)

    def require_recovery(self, operation_id, token, epoch, error_code):
        if not isinstance(error_code, str) or not re.fullmatch('[a-z_]{1,80}', error_code):
            raise ValueError('需要不含秘密的错误代码。')
        self._update(operation_id, token, epoch, error_code=error_code)

    def complete(self, operation_id, token, epoch, health):
        with self._write() as db:
            row = db.execute('SELECT * FROM operation WHERE id=?', (operation_id,)).fetchone()
            if (row is None or row['status'] != 'running' or row['phase'] != 'health'
                    or row['epoch'] != epoch or not secrets.compare_digest(row['lease_hash'] or '', hashlib.sha256(token.encode()).hexdigest())):
                raise InstallConflict('安装尚未到达健康验证阶段，或执行身份已失效。')
            plan = json.loads(row['plan'])
            expected = {'status': 'ready', 'instance_id': plan['instance_id'], 'release_digest': plan.get('release_digest')}
            if health != expected or not expected['release_digest']:
                raise InstallConflict('运行服务的身份与安装计划不一致。')
            db.execute("UPDATE operation SET status='succeeded',lease_hash=NULL,updated_at=? WHERE id=?", (time.time(), operation_id))
