"""Fast, persistent admission for explicit continuation of an unstarted backup.

The single OS-leased agent performs the underlying readonly reconciliation and
long-running job. Public RPC threads only submit/read this bounded local queue.
Same-key retries return the same request, including failure/interruption.
"""
import hashlib
import hmac
import json
import secrets
import sqlite3
import time
import uuid

from .state import InstallConflict


class BackupResumeRequests:
    def __init__(self, backups):
        self.backups, self.store = backups, backups.store
        with self.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS backup_resume_request (
                id TEXT PRIMARY KEY,key_hash TEXT NOT NULL UNIQUE,backup_id TEXT NOT NULL,
                actor_hash TEXT NOT NULL,session_hash TEXT NOT NULL,expected_epoch INTEGER NOT NULL,
                input_hash TEXT NOT NULL,status TEXT NOT NULL,epoch INTEGER NOT NULL DEFAULT 0,
                token_hash TEXT,error_code TEXT NOT NULL DEFAULT '',expires_at REAL NOT NULL,
                created_at REAL NOT NULL,updated_at REAL NOT NULL)''')
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_backup_resume ON backup_resume_request(backup_id) WHERE status IN ('queued','running')")
            db.execute("CREATE INDEX IF NOT EXISTS queued_backup_resumes ON backup_resume_request(created_at,id) WHERE status='queued'")

    def _hash(self, row):
        body = {key: row[key] for key in ('id','key_hash','backup_id','actor_hash','session_hash','expected_epoch','expires_at')}
        encoded = json.dumps(body,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
        return hmac.digest(self.backups.coordinator.key, b'backup-resume-v1\0' + encoded, 'sha256').hex()

    def _authenticated(self, row):
        if not hmac.compare_digest(self._hash(row),row['input_hash']):
            raise InstallConflict('原备份继续请求关联无法验证。')
        return dict(row)

    def _bound(self, identity, actor_digest, session_digest):
        self.backups._bindings(actor_digest,session_digest)
        if not isinstance(identity,str) or str(uuid.UUID(identity))!=identity:
            raise ValueError('继续请求标识无效。')
        with self.store._write() as db:
            row=db.execute('SELECT * FROM backup_resume_request WHERE id=?',[identity]).fetchone()
        if (row is None or not hmac.compare_digest(row['actor_hash'],actor_digest)
                or not hmac.compare_digest(row['session_hash'],session_digest)):
            raise InstallConflict('继续请求不属于当前部署授权会话。')
        self.backups._record(row['backup_id'])
        return self._authenticated(row)

    def _public(self,row):
        self._authenticated(row)
        origin = self.backups._record(row['backup_id'])
        result = self.backups.record(row['backup_id'],origin['installation_id'],actor_digest=row['actor_hash'],session_digest=row['session_hash']) if row['status']=='succeeded' else None
        return {key:row[key] for key in ('id','backup_id','status','epoch','error_code','expires_at','created_at','updated_at')} | {'result':result}

    def get(self, identity, *, actor_digest,session_digest):
        return self._public(self._bound(identity,actor_digest,session_digest))

    def by_key(self, request_key, *, actor_digest,session_digest):
        self.backups._bindings(actor_digest,session_digest)
        key=self.backups._key(request_key)
        with self.store._write() as db:
            row=db.execute('SELECT id FROM backup_resume_request WHERE key_hash=?',[key]).fetchone()
        return self.get(row['id'],actor_digest=actor_digest,session_digest=session_digest) if row else None

    def submit(self, request_key, backup_id, *, actor_digest,session_digest,confirmation):
        if confirmation!='RESUME UNSTARTED BACKUP':
            raise ValueError('必须明确确认仅继续核对后的原未启动备份。')
        self.backups._bindings(actor_digest,session_digest)
        self.backups._record(backup_id)
        key=self.backups._key(request_key)
        old=self.by_key(request_key,actor_digest=actor_digest,session_digest=session_digest)
        if old is not None:
            if old['backup_id']!=backup_id:raise InstallConflict('原继续请求属于不同备份。')
            return old
        state=self.backups.journal.get(backup_id)
        if state['state']!='needs_recovery' or not callable(getattr(self.backups.adapter,'resume_created',None)):
            raise InstallConflict('原备份不在可提交核对继续的状态。')
        now=time.time()
        row={'id':str(uuid.uuid4()),'key_hash':key,'backup_id':backup_id,'actor_hash':actor_digest,
             'session_hash':session_digest,'expected_epoch':state['epoch'],'expires_at':now+300}
        try:
            with self.store._write() as db:
                old=db.execute('SELECT * FROM backup_resume_request WHERE key_hash=?',[key]).fetchone()
                if old:
                    self._authenticated(old)
                    if tuple(old[k] for k in ('backup_id','actor_hash','session_hash')) != (backup_id,actor_digest,session_digest):
                        raise InstallConflict('原继续请求的目标或会话不同。')
                    identity=old['id']
                else:
                    current=db.execute('SELECT state,epoch FROM maintenance_operation WHERE id=?',[backup_id]).fetchone()
                    if current is None or current['state']!='needs_recovery' or current['epoch']!=state['epoch']:
                        raise InstallConflict('原备份状态已经变化。')
                    db.execute("INSERT INTO backup_resume_request VALUES(?,?,?,?,?,?,?,'queued',0,NULL,'',?,?,?)",
                        [row[k] for k in ('id','key_hash','backup_id','actor_hash','session_hash','expected_epoch')]
                        +[self._hash(row),row['expires_at'],now,now])
                    identity=row['id']
        except sqlite3.IntegrityError:
            raise InstallConflict('已有原备份继续请求，先查回原结果。') from None
        return self.get(identity,actor_digest=actor_digest,session_digest=session_digest)

    def _claim(self):
        with self.store._write() as db:
            row=db.execute("SELECT * FROM backup_resume_request WHERE status='queued' ORDER BY created_at,id LIMIT 1").fetchone()
            if row is None:return None
            row=self._authenticated(row);token=secrets.token_urlsafe(32)
            db.execute("UPDATE backup_resume_request SET status='running',epoch=epoch+1,token_hash=?,updated_at=? WHERE id=? AND status='queued'",
                [hashlib.sha256(token.encode()).hexdigest(),time.time(),row['id']])
            return dict(db.execute('SELECT * FROM backup_resume_request WHERE id=?',[row['id']]).fetchone()),token

    def _finish(self,row,token,status,error_code=''):
        if status not in ('failed','succeeded') or error_code not in ('','request_expired','original_state_changed','inspection_required'):
            raise ValueError('继续请求结束状态无效。')
        with self.store._write() as db:
            changed=db.execute('''UPDATE backup_resume_request SET status=?,error_code=?,token_hash=NULL,updated_at=?
                WHERE id=? AND status='running' AND epoch=? AND token_hash=?''',
                [status,error_code,time.time(),row['id'],row['epoch'],hashlib.sha256(token.encode()).hexdigest()]).rowcount
            if changed!=1:raise InstallConflict('原继续请求的执行代次已失效。')

    def run_next(self):
        claimed=self._claim()
        if claimed is None:return None
        row,token=claimed
        if row['expires_at']<=time.time():
            status,error_code='failed','request_expired'
        else:
            try:
                state=self.backups.journal.get(row['backup_id'])
                if state['state']!='needs_recovery' or state['epoch']!=row['expected_epoch']:
                    status,error_code='failed','original_state_changed'
                else:
                    result=self.backups._resume_for_deployment(row['backup_id'],actor_digest=row['actor_hash'],
                        session_digest=row['session_hash'])
                    status,error_code=('succeeded','') if result['status']=='succeeded' else ('failed','inspection_required')
            except Exception:
                status,error_code='failed','inspection_required'
        self._finish(row,token,status,error_code)
        return self.get(row['id'],actor_digest=row['actor_hash'],session_digest=row['session_hash'])

    def interrupt_running(self):
        with self.store._write() as db:
            return db.execute("""UPDATE backup_resume_request SET status='needs_recovery',epoch=epoch+1,
                token_hash=NULL,error_code='controller_interrupted',updated_at=? WHERE status='running'""", [time.time()]).rowcount
