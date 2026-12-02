"""Durable one-use confirmation, not permission to resume SQL or requeue.

Only trusted deployment coordination code may use this storage primitive.
Callers must authenticate/authorize their actor and session, validate the signed
release and obtain a fresh full resource/database inspection. Digests supplied
here are bindings, not assertions that any of those checks have happened.
Confirmed receipts remain pending for explicit, fenced reconciliation; opening
a page or reopening this journal never starts an installation.
"""
import hashlib
import re
import secrets
import time
import uuid

from .state import InstallConflict


def _digest(value):
    if not isinstance(value, str) or not re.fullmatch('[a-f0-9]{64}', value):
        raise ValueError('恢复核对只接受固定摘要，不接受身份明文或任意配置。')
    return value


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


class RecoveryReviews:
    def __init__(self, store):
        self.store = store
        with store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS recovery_review (
                id TEXT PRIMARY KEY, operation_id TEXT NOT NULL, token_hash TEXT NOT NULL,
                epoch INTEGER NOT NULL, phase TEXT NOT NULL, plan_hash TEXT NOT NULL,
                private_hash TEXT NOT NULL, sealed_hash TEXT NOT NULL,
                actor_hash TEXT NOT NULL, session_hash TEXT NOT NULL, snapshot_hash TEXT NOT NULL,
                database_epoch INTEGER NOT NULL, target_epoch INTEGER NOT NULL,
                expires_at REAL NOT NULL, state TEXT NOT NULL
                    CHECK(state IN ('issued','superseded','confirmed')),
                receipt TEXT, created_at REAL NOT NULL, confirmed_at REAL, finished_at REAL)''')
            columns={row['name'] for row in db.execute('PRAGMA table_info(recovery_review)')}
            if 'finished_at' not in columns:
                db.execute('ALTER TABLE recovery_review ADD COLUMN finished_at REAL')
            index=db.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name='one_confirmed_recovery'").fetchone()
            if index and 'finished_at' not in index['sql']:
                db.execute('DROP INDEX one_confirmed_recovery')
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_confirmed_recovery ON recovery_review(operation_id) WHERE state='confirmed' AND finished_at IS NULL")

    @staticmethod
    def _original(db, operation_id):
        row = db.execute('''SELECT o.*,p.fingerprint AS private_hash,p.sealed
            FROM operation o JOIN private_parameter p ON p.operation_id=o.id WHERE o.id=?''', [operation_id]).fetchone()
        if (row is None or row['status'] != 'needs_recovery' or not 1 <= row['epoch'] < 2**63 - 1
                or _hash(row['plan']) != row['fingerprint']):
            raise InstallConflict('原安装不在可核对状态，或缺少原私有配置。')
        _digest(row['private_hash'])
        return row

    def issue(self, operation_id, *, actor_digest, session_digest, snapshot_digest, database_epoch, ttl=300):
        for value in (actor_digest, session_digest, snapshot_digest):
            _digest(value)
        if (type(database_epoch) is not int or not 1 <= database_epoch < 2**63
                or type(ttl) is not int or not 1 <= ttl <= 3600):
            raise ValueError('恢复核对代次或有效期无效。')
        token = secrets.token_urlsafe(32)
        identity = str(uuid.uuid4())
        now = time.time()
        with self.store._write() as db:
            original = self._original(db, operation_id)
            if database_epoch > original['epoch']:
                raise ValueError('数据库代次超出原根任务；必须先查回已有确认的结果。')
            if db.execute("SELECT 1 FROM recovery_review WHERE operation_id=? AND state='confirmed' AND finished_at IS NULL", [operation_id]).fetchone():
                raise InstallConflict('已有确认待核对执行结果，不能再创建另一恢复。')
            if db.execute('SELECT count(*) FROM recovery_review WHERE operation_id=?', [operation_id]).fetchone()[0] >= 128:
                raise InstallConflict('恢复核对记录已达到限制，请由部署管理员核对。')
            db.execute("UPDATE recovery_review SET state='superseded' WHERE operation_id=? AND state='issued'", [operation_id])
            db.execute('''INSERT INTO recovery_review(id,operation_id,token_hash,epoch,phase,plan_hash,private_hash,sealed_hash,
                actor_hash,session_hash,snapshot_hash,database_epoch,target_epoch,expires_at,state,receipt,created_at,confirmed_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)''', (
                identity, operation_id, _hash(token), original['epoch'], original['phase'], original['fingerprint'],
                original['private_hash'], hashlib.sha256(bytes(original['sealed'])).hexdigest(),
                actor_digest, session_digest, snapshot_digest, database_epoch, original['epoch'] + 1,
                now + ttl, 'issued', None, now))
        return {'id': identity, 'token': token, 'operation_id': operation_id,
                'epoch': original['epoch'], 'expires_at': now + ttl}

    @staticmethod
    def _receipt(row, new_confirmation):
        return {'id': row['id'], 'operation_id': row['operation_id'], 'receipt': row['receipt'],
                'epoch': row['epoch'], 'phase': row['phase'], 'database_epoch': row['database_epoch'],
                'target_epoch': row['target_epoch'], 'snapshot_digest': row['snapshot_hash'],
                'new_confirmation': new_confirmation, 'state': 'confirmed', 'recovery_queued': False,
                'confirmation_active': row['finished_at'] is None}

    def accept(self, review_id, token, *, actor_digest, session_digest, snapshot_digest):
        for value in (actor_digest, session_digest, snapshot_digest):
            _digest(value)
        if not isinstance(token, str) or not 1 <= len(token) <= 128:
            raise InstallConflict('恢复确认无效或已失效。')
        now = time.time()
        with self.store._write() as db:
            row = db.execute('SELECT * FROM recovery_review WHERE id=?', [review_id]).fetchone()
            if (row is None or not secrets.compare_digest(row['token_hash'], _hash(token))
                    or not secrets.compare_digest(row['actor_hash'], actor_digest)
                    or not secrets.compare_digest(row['session_hash'], session_digest)
                    or not secrets.compare_digest(row['snapshot_hash'], snapshot_digest)
                    or row['state'] == 'superseded'):
                raise InstallConflict('恢复确认身份、会话或核对结果不匹配。')
            if row['finished_at'] is not None:
                result=self._receipt(row,False)
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='recovery_execution'").fetchone():
                    queued=db.execute("SELECT 1 FROM recovery_execution WHERE review_id=? AND state='queued'",[row['id']]).fetchone()
                    result['recovery_queued']=bool(queued)
                return result
            original = self._original(db, row['operation_id'])
            if ((original['epoch'], original['phase'], original['fingerprint'], original['private_hash'],
                 hashlib.sha256(bytes(original['sealed'])).hexdigest()) !=
                    (row['epoch'], row['phase'], row['plan_hash'], row['private_hash'], row['sealed_hash'])):
                raise InstallConflict('核对后的原安装或私有配置已变化；没有恢复。')
            if row['state'] == 'confirmed':
                # Idempotent receipt lookup, never another execution grant.
                return self._receipt(row, False)
            if row['expires_at'] <= now:
                raise InstallConflict('恢复核对已过期，请重新核对原任务。')
            receipt = str(uuid.uuid4())
            changed = db.execute("UPDATE recovery_review SET state='confirmed',receipt=?,confirmed_at=? WHERE id=? AND state='issued'",
                                 [receipt, now, review_id]).rowcount
            if changed != 1:
                raise InstallConflict('恢复核对状态已变化。')
            row = db.execute('SELECT * FROM recovery_review WHERE id=?', [review_id]).fetchone()
            return self._receipt(row, True)

    def pending(self):
        with self.store._write() as db:
            rows = db.execute("SELECT * FROM recovery_review WHERE state='confirmed' AND finished_at IS NULL ORDER BY created_at LIMIT 128").fetchall()
            return [self._receipt(row, False) for row in rows]

    def bound_review(self,review_id,token,*,actor_digest,session_digest):
        """Private authenticated lookup BEFORE any resource/SQL side effects."""
        for value in (actor_digest,session_digest):_digest(value)
        if not isinstance(token,str) or not 1<=len(token)<=128:raise InstallConflict('恢复确认无效。')
        with self.store._write() as db:
            row=db.execute('SELECT * FROM recovery_review WHERE id=?',[review_id]).fetchone()
            if (row is None or row['state']=='superseded'
                    or not secrets.compare_digest(row['token_hash'],_hash(token))
                    or not secrets.compare_digest(row['actor_hash'],actor_digest)
                    or not secrets.compare_digest(row['session_hash'],session_digest)
                    or row['state']=='issued' and row['expires_at']<=time.time()):
                raise InstallConflict('恢复确认身份、会话或有效期不匹配。')
            if row['finished_at'] is None:
                original=self._original(db,row['operation_id'])
                if ((original['epoch'],original['phase'],original['fingerprint'],original['private_hash'],hashlib.sha256(bytes(original['sealed'])).hexdigest())
                        !=(row['epoch'],row['phase'],row['plan_hash'],row['private_hash'],row['sealed_hash'])):
                    raise InstallConflict('原任务或私有配置已变化，未执行恢复核对。')
            return {'id':row['id'],'operation_id':row['operation_id'],'epoch':row['epoch'],
                    'database_epoch':row['database_epoch'],'target_epoch':row['target_epoch'],
                    'snapshot_digest':row['snapshot_hash'],'receipt':row['receipt'],
                    'finished':row['finished_at'] is not None,'state':row['state']}

    def confirmed(self, receipt):
        """Private worker lookup; possession alone is not Web/deployment authorization."""
        with self.store._write() as db:
            row=self._confirmed_row(db,receipt)
            return self._receipt(row, False)

    def _confirmed_row(self,db,receipt):
        row=db.execute("SELECT * FROM recovery_review WHERE receipt=? AND state='confirmed' AND finished_at IS NULL",[receipt]).fetchone()
        if row is None:raise InstallConflict('没有属于原任务的有效恢复确认。')
        original=self._original(db,row['operation_id'])
        if ((original['epoch'],original['phase'],original['fingerprint'],original['private_hash'],
             hashlib.sha256(bytes(original['sealed'])).hexdigest()) !=
                (row['epoch'],row['phase'],row['plan_hash'],row['private_hash'],row['sealed_hash'])):
            raise InstallConflict('原恢复确认所绑定的任务或私有配置已变化。')
        return row

    def close(self,receipt,*,permit):
        """Finish resource-only confirmation; keep its immutable audit references."""
        from .coordinator import OperationPermit
        if not isinstance(permit,OperationPermit):raise InstallConflict('缺少部署互斥许可。')
        permit.check(self.store)
        with self.store._write() as db:
            row=self._confirmed_row(db,receipt)
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='recovery_execution'").fetchone():
                if db.execute('SELECT 1 FROM recovery_execution WHERE review_id=?',[row['id']]).fetchone():
                    raise InstallConflict('数据库推进已有准备记录，必须先查回执行结果。')
            db.execute('UPDATE recovery_review SET finished_at=? WHERE id=?',[time.time(),row['id']])
