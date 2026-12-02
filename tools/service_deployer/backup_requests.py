"""Asynchronous deployment-admin backup admission, outside the business PG.

An explicitly supplied deployment adapter owns all paths/keys/commands. RPC
accepts only the original successful installation and identity-bound request.
Installation and maintenance reserve the very same SQLite control boundary.
This queue never interprets a transport timeout as a safe rerun.
"""
import hashlib
import hmac
import json
import re
import time
import uuid

from .backup_state import MaintenanceStore
from .release import PG_BACKUP_CLIENT_CAPABILITY
from .state import InstallConflict
from .capacity import CapacityError


def _encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def _identity(value):
    if not isinstance(value, str):
        raise ValueError('维护任务标识无效。')
    try:
        if str(uuid.UUID(value)) != value:
            raise ValueError()
    except ValueError:
        raise ValueError('维护任务标识无效。') from None
    return value


class BackupRequests:
    def __init__(self, coordinator, adapter=None):
        self.coordinator, self.store, self.adapter = coordinator, coordinator.store, adapter
        self.journal = MaintenanceStore(self.store)
        with self.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS backup_request (
                id TEXT PRIMARY KEY, key_hash TEXT NOT NULL UNIQUE,
                installation_id TEXT NOT NULL, installation_digest TEXT NOT NULL,
                actor_hash TEXT NOT NULL, session_hash TEXT NOT NULL,
                input_hash TEXT NOT NULL, service_operation_id TEXT,
                created_at REAL NOT NULL)''')
            columns = {column['name'] for column in db.execute('PRAGMA table_info(backup_request)')}
            for name in ('source_head', 'source_release_digest'):
                if name not in columns:
                    db.execute(f'ALTER TABLE backup_request ADD COLUMN {name} TEXT')
            db.execute('CREATE INDEX IF NOT EXISTS backup_history ON backup_request(installation_id,created_at DESC,id DESC)')

    @staticmethod
    def _bindings(actor_digest, session_digest):
        if any(not isinstance(value, str) or not re.fullmatch('[a-f0-9]{64}', value)
               for value in (actor_digest, session_digest)):
            raise ValueError('维护请求必须绑定当前部署授权身份和会话。')

    @staticmethod
    def _key(request_key):
        if not isinstance(request_key, str) or not re.fullmatch('[A-Za-z0-9_.:-]{16,160}', request_key):
            raise ValueError('维护请求幂等标识无效。')
        return hashlib.sha256(request_key.encode()).hexdigest()

    def _hash(self, value):
        return hmac.digest(self.coordinator.key, b'backup-control-v1\0' + _encoded(value), 'sha256').hex()

    def _installation_digest(self, operation):
        body = {key: operation[key] for key in ('id', 'epoch', 'plan')}
        binding = getattr(self.adapter, 'binding_digest', None)
        if binding is not None:
            if not isinstance(binding, str) or not re.fullmatch('[a-f0-9]{64}', binding):
                raise ValueError('维护适配器的私有策略关联无效。')
            body['adapter_binding'] = binding
        return hashlib.sha256(_encoded(body)).hexdigest()

    def _ready(self, installation_id):
        operation = self.store.get(_identity(installation_id))
        if operation['status'] != 'succeeded' or operation['plan'].get('instance_id') != self.coordinator.storage.target_instance:
            raise InstallConflict('原安装尚未成功或不属于当前部署实例。')
        release = self.coordinator.releases.get(operation['plan'].get('release_digest'))
        if (release is None or PG_BACKUP_CLIENT_CAPABILITY not in getattr(release, 'capabilities', ())
                or self.adapter is None or not self.adapter.supported(operation, release)):
            raise ValueError('此安装尚无已批准的包内备份适配器。')
        return operation

    @staticmethod
    def source_version(row):
        head, release = row['source_head'], row['source_release_digest']
        if head is None and release is None:
            return None
        if any(not isinstance(value, str) or not re.fullmatch('[a-f0-9]{64}', value)
               for value in (head, release)):
            raise InstallConflict('原备份的应用版本关联无效。')
        return {'head_fingerprint': head, 'release_digest': release}

    @classmethod
    def source_release_digest(cls, installation, row):
        version = cls.source_version(row)
        return version['release_digest'] if version else installation['plan']['release_digest']

    def _current_source(self, installation, db):
        read = getattr(self.adapter, 'source_version', None)
        source = read(installation, db) if callable(read) else None
        if source is not None:
            if not isinstance(source, dict) or set(source) != {'head_fingerprint', 'release_digest'}:
                raise InstallConflict('备份适配器返回了无效的当前应用版本。')
            self.source_version({'source_head': source['head_fingerprint'],
                                 'source_release_digest': source['release_digest']})
        return source

    def _execution_options(self, installation, row):
        source = self.source_version(row)
        with self.store._write() as db:
            if self._current_source(installation, db) != source:
                raise InstallConflict('原备份绑定的当前应用已变化，未启动备份。')
        return {'source': source} if source else {}

    def capability(self, installation_id):
        try:
            installation = self._ready(installation_id)
            with self.store._write() as db:
                self._current_source(installation, db)
            supported = True
        except (InstallConflict, ValueError):
            supported = False
        return {'supported': supported, 'protocol': 1, 'asynchronous': True,
                'installation_id': installation_id,
                'reason': '' if supported else 'installed_release_or_adapter_unavailable'}

    def _authenticated(self, row):
        body = {key: row[key] for key in ('id', 'key_hash', 'installation_id', 'installation_digest',
                                         'actor_hash', 'session_hash')}
        source = self.source_version(row)
        if source is not None:
            body['source_version'] = source
        if not hmac.compare_digest(self._hash(body), row['input_hash']):
            raise InstallConflict('维护请求关联无法验证，未执行或采用替代参数。')
        return dict(row)

    def _public(self, row):
        self._authenticated(row)
        # A completion may happen after the identity lookup. Read both halves
        # again in one snapshot, so succeeded can never carry an older receipt.
        with self.store._write() as db:
            current = db.execute('SELECT * FROM backup_request WHERE id=?', [row['id']]).fetchone()
            if current is None or not hmac.compare_digest(current['input_hash'], row['input_hash']):
                raise InstallConflict('维护请求关联已变化。')
            current = self._authenticated(current)
            state = self.journal._public(db.execute(
                'SELECT * FROM maintenance_operation WHERE id=?', [row['id']]).fetchone())
        return {**state, 'status': state['state'], 'installation_id': current['installation_id'],
                'service_operation_id': current['service_operation_id'], 'created_at': current['created_at']}

    def _scope(self, installation_id):
        operation = self.store.get(_identity(installation_id))
        if operation['plan'].get('instance_id') != self.coordinator.storage.target_instance:
            raise InstallConflict('备份历史不属于当前部署实例。')
        return operation

    def _record(self, identity):
        with self.store._write() as db:
            row = db.execute('SELECT * FROM backup_request WHERE id=?', [_identity(identity)]).fetchone()
        if row is None:
            raise InstallConflict('备份记录不存在。')
        row = self._authenticated(row)
        self._scope(row['installation_id'])
        return row

    def record(self, identity, installation_id, *, actor_digest, session_digest):
        """Deployment-admin readonly record, including older maintenance sessions.

        Origin bindings remain immutable and private. Action requests have their
        own current administrator/session binding, separate from creation origin.
        """
        self._bindings(actor_digest, session_digest)
        self._scope(installation_id)
        row = self._record(identity)
        if row['installation_id'] != installation_id:
            raise InstallConflict('备份记录不属于选定安装。')
        return {**self._public(row), 'origin_current_session': row['actor_hash'] == actor_digest and row['session_hash'] == session_digest}

    def records(self, installation_id, *, cursor, actor_digest, session_digest):
        self._bindings(actor_digest, session_digest)
        self._scope(installation_id)
        params = [installation_id]
        condition = ''
        with self.store._write() as db:
            if cursor is not None:
                anchor = db.execute('SELECT created_at FROM backup_request WHERE id=? AND installation_id=?',
                                    [_identity(cursor), installation_id]).fetchone()
                if anchor is None:
                    raise InstallConflict('备份历史游标不存在或不属于选定安装。')
                condition = ' AND (b.created_at<? OR (b.created_at=? AND b.id<?))'
                params += [anchor['created_at'], anchor['created_at'], cursor]
            rows = db.execute('''SELECT b.*,m.kind AS m_kind,m.state AS m_state,m.phase AS m_phase,
                    m.epoch AS m_epoch,m.updated_at AS m_updated FROM backup_request b
                    JOIN maintenance_operation m ON m.id=b.id WHERE b.installation_id=?''' + condition
                    + ' ORDER BY b.created_at DESC,b.id DESC LIMIT 26', params).fetchall()
            active = db.execute("SELECT b.id FROM maintenance_operation m JOIN backup_request b ON b.id=m.id WHERE m.state!='succeeded' LIMIT 1").fetchone()
            records = []
            for row in rows[:25]:
                self._authenticated(row)
                records.append({'id':row['id'],'kind':row['m_kind'],'state':row['m_state'],'status':row['m_state'],
                    'phase':row['m_phase'],'epoch':row['m_epoch'],'updated_at':row['m_updated'],
                    'created_at':row['created_at'],'installation_id':row['installation_id'],
                    'service_operation_id':row['service_operation_id'],
                    'origin_current_session':row['actor_hash']==actor_digest and row['session_hash']==session_digest})
        return {'records':records,'next_cursor':records[-1]['id'] if len(rows)>25 else None,
                'active_backup_id':active['id'] if active else None}

    def _resume_for_deployment(self, request_id, *, actor_digest, session_digest):
        """Worker only. The resume queue audits the current authorized actor;
        the immutable original backup still governs secrets, scope and parameters.
        """
        self._bindings(actor_digest, session_digest)
        origin = self._record(request_id)
        return self.resume_created(request_id, actor_digest=origin['actor_hash'],
            session_digest=origin['session_hash'], confirmation='RESUME UNSTARTED BACKUP')

    def _bound(self, identity, actor_digest, session_digest):
        self._bindings(actor_digest, session_digest)
        with self.store._write() as db:
            row = db.execute('SELECT * FROM backup_request WHERE id=?', [_identity(identity)]).fetchone()
        if (row is None or not hmac.compare_digest(row['actor_hash'], actor_digest)
                or not hmac.compare_digest(row['session_hash'], session_digest)):
            raise InstallConflict('维护请求不存在或不属于当前授权会话。')
        return self._authenticated(row)

    def get(self, request_id, *, actor_digest, session_digest):
        return self._public(self._bound(request_id, actor_digest, session_digest))

    def by_key(self, request_key, *, actor_digest, session_digest):
        self._bindings(actor_digest, session_digest)
        key = self._key(request_key)
        with self.store._write() as db:
            row = db.execute('SELECT id FROM backup_request WHERE key_hash=?', [key]).fetchone()
        return self.get(row['id'], actor_digest=actor_digest, session_digest=session_digest) if row else None

    def submit(self, request_key, installation_id, *, actor_digest, session_digest):
        self._bindings(actor_digest, session_digest)
        key = self._key(request_key)
        _identity(installation_id)
        old = self.by_key(request_key, actor_digest=actor_digest, session_digest=session_digest)
        if old is not None:
            if old['installation_id'] != installation_id:
                raise InstallConflict('原维护请求属于不同安装，未覆盖。')
            return old
        installation = self._ready(installation_id)
        fingerprint = self._installation_digest(installation)
        # The original installation state is checked again under the same write
        # transaction which reserves maintenance and inserts the request binding.
        with self.store._write() as db:
            old = db.execute('SELECT * FROM backup_request WHERE key_hash=?', [key]).fetchone()
            if old is not None:
                self._authenticated(old)
                if (old['installation_id'] != installation_id or old['actor_hash'] != actor_digest
                        or old['session_hash'] != session_digest):
                    raise InstallConflict('原维护请求身份或目标不同，未覆盖。')
                identity = old['id']
            else:
                latest = self.store._public(db.execute('SELECT * FROM operation WHERE id=?', [installation_id]).fetchone())
                if latest['status'] != 'succeeded' or self._installation_digest(latest) != fingerprint:
                    raise InstallConflict('核对期间原安装发生变化。')
                source = self._current_source(latest, db)
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='application_upgrade_request'").fetchone():
                    if db.execute('''SELECT 1 FROM application_upgrade_request WHERE deployment_id=?
                                     AND status IN ('queued','running','needs_recovery') LIMIT 1''',
                                  [latest['plan']['instance_id']]).fetchone():
                        raise InstallConflict('应用升级任务尚未核对完毕，请在其结束后创建备份。')
                body = {'key_hash': key, 'installation_id': installation_id,
                    'installation_digest': fingerprint, 'actor_hash': actor_digest, 'session_hash': session_digest}
                if source is not None:
                    body['source_version'] = source
                request_digest = self._hash(body)
                journal = self.journal._create(db, 'backup', 'backup-' + key,
                    {'instance_id': installation['plan']['instance_id'], 'request_digest': request_digest})
                identity = journal['id']
                body['id'] = identity
                db.execute('''INSERT INTO backup_request(id,key_hash,installation_id,installation_digest,actor_hash,
                    session_hash,input_hash,service_operation_id,created_at,source_head,source_release_digest)
                    VALUES(?,?,?,?,?,?,?,NULL,?,?,?)''',
                    [identity, key, installation_id, fingerprint, actor_digest, session_digest,
                     self._hash(body), time.time(), (source or {}).get('head_fingerprint'),
                     (source or {}).get('release_digest')])
        return self.get(identity, actor_digest=actor_digest, session_digest=session_digest)

    def _claim(self):
        with self.store._write() as db:
            # The explicit partial-index predicate bounds an idle poll to the
            # single active maintenance row, independent of completed history.
            row = db.execute('''SELECT b.* FROM maintenance_operation m JOIN backup_request b ON b.id=m.id
                WHERE m.state!='succeeded' AND m.state='queued' LIMIT 1''').fetchone()
        if row is None:
            return None
        row = self._authenticated(row)
        return row, self.journal.claim(row['id'])

    def _finish(self, row, token, result, *, failure_phase='inspect_required'):
        if failure_phase not in ('inspect_required','capacity_wait'):
            raise ValueError('未知的备份失败阶段。')
        operation_id = None
        if result is not None:
            expected = {'request_id', 'instance_id', 'release_digest', 'operation'}
            installation = self.store.get(row['installation_id'])
            if (not isinstance(result, dict) or set(result) != expected or result['request_id'] != row['id']
                    or result['instance_id'] != installation['plan']['instance_id']
                    or result['release_digest'] != self.source_release_digest(installation, row)):
                raise InstallConflict('备份结果未绑定原请求和发行身份。')
            receipt = result['operation']
            if (not isinstance(receipt, dict)
                    or set(receipt) != {'id', 'kind', 'state', 'phase', 'epoch', 'updated_at'}
                    or receipt['kind'] != 'backup' or receipt['state'] != 'succeeded'
                    or receipt['phase'] != 'complete' or type(receipt['epoch']) is not int or receipt['epoch'] < 1
                    or type(receipt['updated_at']) not in (int, float)):
                raise InstallConflict('包内备份未完成，不能标记成功。')
            operation_id = _identity(receipt['id'])
        with self.store._write() as db:
            current = db.execute('SELECT * FROM backup_request WHERE id=?', [row['id']]).fetchone()
            if current is None or self._authenticated(current)['input_hash'] != row['input_hash']:
                raise InstallConflict('维护请求关联已变化。')
            self.journal._phase(db, row['id'], token, 'complete' if result is not None else failure_phase,
                                state='succeeded' if result is not None else 'needs_recovery')
            if operation_id is not None:
                db.execute('UPDATE backup_request SET service_operation_id=? WHERE id=?', [operation_id, row['id']])

    def run_next(self):
        with self.coordinator.exclusive_operation() as permit:
            claimed = self._claim()
            if claimed is None:
                return None
            row, token = claimed
            try:
                installation = self._ready(row['installation_id'])
                if self._installation_digest(installation) != row['installation_digest']:
                    raise InstallConflict('原安装计划或执行代次已变化。')
                options = self._execution_options(installation, row)
                result = self.adapter.create(installation, row['id'], permit=permit, **options)
                self._finish(row, token, result)
            except Exception as error:
                # Do not persist adapter tracebacks, DB strings, private paths,
                # keys or raw subprocess output. An unknown result stays locked.
                self._finish(row, token, None,failure_phase='capacity_wait' if isinstance(error,CapacityError) else 'inspect_required')
            return self.get(row['id'], actor_digest=row['actor_hash'], session_digest=row['session_hash'])

    def interrupt_running(self):
        """Call only after taking the OS AgentLease; never from an RPC handler."""
        with self.store._write() as db:
            return db.execute('''UPDATE maintenance_operation SET state='needs_recovery',phase='inspect_required',
                epoch=epoch+1,token_hash=NULL,updated_at=? WHERE state='running'
                AND id IN (SELECT id FROM backup_request)''', [time.time()]).rowcount

    def resume_created(self, request_id, *, actor_digest, session_digest, confirmation):
        if confirmation != 'RESUME UNSTARTED BACKUP':
            raise ValueError('必须明确确认仅继续已核对且从未启动的原备份任务。')
        row = self._bound(request_id, actor_digest, session_digest)
        with self.coordinator.exclusive_operation() as permit:
            state = self.journal.get(row['id'])['state']
            if state == 'succeeded':
                return self.get(row['id'], actor_digest=actor_digest, session_digest=session_digest)
            if state != 'needs_recovery':
                raise InstallConflict('原备份不在等待核对状态。')
            installation = self._ready(row['installation_id'])
            if self._installation_digest(installation) != row['installation_digest']:
                raise InstallConflict('原备份的安装或私有适配器策略已变化。')
            recover = getattr(self.adapter, 'resume_created', None)
            if not callable(recover):
                raise ValueError('当前适配器不支持已创建未启动任务的核对继续。')
            tokens = []
            def ready():
                permit.check(self.store)
                if tokens:
                    raise InstallConflict('原备份已经取得本次继续身份。')
                tokens.append(self.journal.claim_unstarted_backup(row['id']))
            try:
                options = self._execution_options(installation, row)
                result = recover(installation, row['id'], permit=permit, on_ready=ready, **options)
                if not tokens:
                    raise InstallConflict('适配器没有完成原任务核对，未接受成功结果。')
                self._finish(row, tokens[0], result)
            except Exception as error:
                if tokens:
                    self._finish(row, tokens[0], None,failure_phase='capacity_wait' if isinstance(error,CapacityError) else 'inspect_required')
            return self.get(row['id'], actor_digest=actor_digest, session_digest=session_digest)
