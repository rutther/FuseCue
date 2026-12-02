"""Persistent admission for original-child continuation or finished-result readback.

The single OS-leased agent performs the underlying original-child reconciliation and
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
from .backup_requests import BackupRequests


class RestoreResumeRequests:
    def __init__(self, restores, *, activations=None, applications=None):
        self.restores, self.store, self.activations = restores, restores.store, activations
        self.applications=applications
        with self.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS restore_resume_request (
                id TEXT PRIMARY KEY,key_hash TEXT NOT NULL UNIQUE,restore_id TEXT NOT NULL,
                actor_hash TEXT NOT NULL,session_hash TEXT NOT NULL,expected_epoch INTEGER NOT NULL,
                input_hash TEXT NOT NULL,status TEXT NOT NULL,epoch INTEGER NOT NULL DEFAULT 0,
                token_hash TEXT,error_code TEXT NOT NULL DEFAULT '',expires_at REAL NOT NULL,
                created_at REAL NOT NULL,updated_at REAL NOT NULL)''')
            if 'action' not in {row['name'] for row in db.execute('PRAGMA table_info(restore_resume_request)')}:
                db.execute("ALTER TABLE restore_resume_request ADD COLUMN action TEXT NOT NULL DEFAULT 'resume_created'")
            columns={row['name'] for row in db.execute('PRAGMA table_info(restore_resume_request)')}
            for column in ('job_doc','job_hash','container_id','result_doc','result_hash'):
                if column not in columns:db.execute('ALTER TABLE restore_resume_request ADD COLUMN '+column+' TEXT')
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_restore_resume ON restore_resume_request(restore_id) WHERE status IN ('queued','running')")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_restore_application ON restore_resume_request(restore_id) WHERE action='start_local' AND status IN ('queued','running','needs_recovery')")
            db.execute("CREATE INDEX IF NOT EXISTS queued_restore_resumes ON restore_resume_request(created_at,id) WHERE status='queued'")
            db.execute('CREATE INDEX IF NOT EXISTS restore_resume_history ON restore_resume_request(restore_id,created_at DESC,id DESC)')

    def _hash(self, row):
        body = {key: row[key] for key in ('id','key_hash','restore_id','actor_hash','session_hash','expected_epoch','expires_at')}
        if row['action'] not in ('resume_created','recover_finished','reconcile_original','reconcile_activation','start_local'):raise InstallConflict('原恢复核对动作无效。')
        # Preserve old queued request MACs; new readback has a distinct meaning.
        if row['action']!='resume_created':body['action']=row['action']
        encoded = json.dumps(body,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
        return hmac.digest(self.restores.coordinator.key, b'restore-resume-v1\0' + encoded, 'sha256').hex()

    def _authenticated(self, row):
        if not hmac.compare_digest(self._hash(row),row['input_hash']):
            raise InstallConflict('原还原继续请求关联无法验证。')
        return dict(row)

    def _bound(self, identity, actor_digest, session_digest):
        BackupRequests._bindings(actor_digest,session_digest)
        if not isinstance(identity,str) or str(uuid.UUID(identity))!=identity:
            raise ValueError('继续请求标识无效。')
        with self.store._write() as db:
            row=db.execute('SELECT * FROM restore_resume_request WHERE id=?',[identity]).fetchone()
        if (row is None or not hmac.compare_digest(row['actor_hash'],actor_digest)
                or not hmac.compare_digest(row['session_hash'],session_digest)):
            raise InstallConflict('继续请求不属于当前部署授权会话。')
        if row['action'] in ('reconcile_original','reconcile_activation','start_local'):self.restores._record(row['restore_id'])
        else:self.restores.get(row['restore_id'],actor_digest=actor_digest,session_digest=session_digest)
        return self._authenticated(row)

    def _public(self,row):
        row=self._authenticated(row)
        origin=self.restores._record(row['restore_id'])
        result = self.restores.record(row['restore_id'],origin['installation_id'],actor_digest=row['actor_hash'],session_digest=row['session_hash']) if row['status']=='succeeded' else None
        public={key:row[key] for key in ('id','restore_id','action','status','epoch','expected_epoch','error_code','expires_at','created_at','updated_at')} | {'result':result,'installation_id':origin['installation_id']}
        if row['action']=='start_local':
            from .managed_local_application import application_result
            public['application']=application_result(self,row)
        return public

    @staticmethod
    def _state_for_action(action):
        return ('awaiting_cutover','local_enabled') if action=='start_local' else (
            'needs_recovery','activation_inspect_required' if action=='reconcile_activation' else 'inspect_required')

    def _start_available(self,restore_id,installation_id,actor_digest,session_digest):
        if self.applications is None or self.activations is None:return False
        with self.store._write() as db:
            pending=db.execute("SELECT 1 FROM restore_resume_request WHERE restore_id=? AND action='start_local' AND status IN ('queued','running','needs_recovery')",[restore_id]).fetchone()
        if pending is not None:return False
        latest=self.activations.latest(restore_id,installation_id,actor_digest=actor_digest,session_digest=session_digest)
        if latest is None or latest['status']!='succeeded' or not latest['local_enabled']:return False
        origin=self.restores._record(restore_id)
        from .network_policy import validate_policy
        try:validate_policy(json.loads(origin['target_doc'])['network_policy'])
        except (ValueError,KeyError,TypeError):return False
        return callable(getattr(self.applications,'start',None))

    def application_capability(self,restore_id,installation_id,*,actor_digest,session_digest):
        root=self.restores.record(restore_id,installation_id,actor_digest=actor_digest,session_digest=session_digest)
        supported=(root['status']=='awaiting_cutover' and root['phase']=='local_enabled'
            and self._start_available(restore_id,installation_id,actor_digest,session_digest))
        url=''
        if root['status']=='awaiting_cutover' and root['phase']=='local_ready':
            latest=self.latest(restore_id,installation_id,actor_digest=actor_digest,session_digest=session_digest)
            if latest and latest['action']=='start_local' and latest['status']=='succeeded' and latest['application']:
                from .network_policy import validate_policy
                url=validate_policy(json.loads(self.restores._record(restore_id)['target_doc'])['network_policy'])['public_url']
        return {'supported':bool(supported),'url':url}

    def get(self, identity, *, actor_digest,session_digest):
        return self._public(self._bound(identity,actor_digest,session_digest))

    def by_key(self, request_key, *, actor_digest,session_digest):
        BackupRequests._bindings(actor_digest,session_digest)
        key=BackupRequests._key(request_key)
        with self.store._write() as db:
            row=db.execute('SELECT id FROM restore_resume_request WHERE key_hash=?',[key]).fetchone()
        return self.get(row['id'],actor_digest=actor_digest,session_digest=session_digest) if row else None

    def record(self,identity,installation_id,*,actor_digest,session_digest):
        BackupRequests._bindings(actor_digest,session_digest)
        from .backup_requests import _identity
        with self.store._write() as db:
            row=db.execute('SELECT * FROM restore_resume_request WHERE id=?',[_identity(identity)]).fetchone()
        if row is None:raise InstallConflict('原任务核对记录不存在。')
        row=self._authenticated(row)
        self.restores.record(row['restore_id'],installation_id,actor_digest=actor_digest,session_digest=session_digest)
        return {**self._public(row),'origin_current_session':row['actor_hash']==actor_digest and row['session_hash']==session_digest}

    def latest(self,restore_id,installation_id,*,actor_digest,session_digest):
        self.restores.record(restore_id,installation_id,actor_digest=actor_digest,session_digest=session_digest)
        with self.store._write() as db:
            row=db.execute('SELECT id FROM restore_resume_request WHERE restore_id=? ORDER BY created_at DESC,id DESC LIMIT 1',[restore_id]).fetchone()
        return self.record(row['id'],installation_id,actor_digest=actor_digest,session_digest=session_digest) if row else None

    def submit(self, request_key, restore_id, *, actor_digest,session_digest,confirmation,action='resume_created',installation_id=None,expected_epoch=None):
        confirmations={'resume_created':'RESUME UNSTARTED RESTORE','recover_finished':'RECOVER COMPLETED RESTORE',
                       'reconcile_original':'RECONCILE ORIGINAL RESTORE','reconcile_activation':'RECONCILE ORIGINAL ACTIVATION',
                       'start_local':'START LOCAL APPLICATION ONLY'}
        if action not in confirmations or confirmation!=confirmations[action]:
            raise ValueError('必须明确确认仅继续核对后的原未启动还原。')
        BackupRequests._bindings(actor_digest,session_digest)
        if action in ('reconcile_original','reconcile_activation','start_local'):
            self.restores.record(restore_id,installation_id,actor_digest=actor_digest,session_digest=session_digest)
            if type(expected_epoch) is not int or expected_epoch<1:raise ValueError('原任务代次无效。')
        else:
            if installation_id is not None or expected_epoch is not None:raise ValueError('旧动作不接受额外授权字段。')
            self.restores.get(restore_id,actor_digest=actor_digest,session_digest=session_digest)
        key=BackupRequests._key(request_key)
        old=self.by_key(request_key,actor_digest=actor_digest,session_digest=session_digest)
        if old is not None:
            if (old['restore_id']!=restore_id or old['action']!=action or
                    (expected_epoch is not None and old['expected_epoch']!=expected_epoch)):raise InstallConflict('原核对请求属于不同还原、代次或动作。')
            return old
        state=self.restores.journal.get(restore_id)
        expected_state,phase=self._state_for_action(action)
        executor=self.activations if action=='reconcile_activation' else self.restores.adapter
        method='reconcile_verified' if action=='reconcile_activation' else action
        available=(self._start_available(restore_id,installation_id,actor_digest,session_digest) if action=='start_local'
                   else callable(getattr(executor,method,None)))
        if (state['state']!=expected_state or state['phase']!=phase or not available
                or (expected_epoch is not None and state['epoch']!=expected_epoch)):
            raise InstallConflict('原还原不在可提交核对继续的状态。')
        now=time.time()
        row={'id':str(uuid.uuid4()),'key_hash':key,'restore_id':restore_id,'actor_hash':actor_digest,
             'session_hash':session_digest,'expected_epoch':state['epoch'],'expires_at':now+300,'action':action}
        try:
            with self.store._write() as db:
                old=db.execute('SELECT * FROM restore_resume_request WHERE key_hash=?',[key]).fetchone()
                if old:
                    self._authenticated(old)
                    if (tuple(old[k] for k in ('restore_id','actor_hash','session_hash','action')) != (restore_id,actor_digest,session_digest,action)
                            or (expected_epoch is not None and old['expected_epoch']!=expected_epoch)):
                        raise InstallConflict('原继续请求的目标或会话不同。')
                    identity=old['id']
                else:
                    current=db.execute('SELECT state,phase,epoch FROM maintenance_operation WHERE id=?',[restore_id]).fetchone()
                    if (current is None or current['state']!=expected_state or current['phase']!=phase
                            or current['epoch']!=state['epoch']):
                        raise InstallConflict('原还原状态已经变化。')
                    db.execute("""INSERT INTO restore_resume_request(id,key_hash,restore_id,actor_hash,session_hash,expected_epoch,input_hash,
                        status,epoch,token_hash,error_code,expires_at,created_at,updated_at,action)
                        VALUES(?,?,?,?,?,?,?,'queued',0,NULL,'',?,?,?,?)""",
                        [row[k] for k in ('id','key_hash','restore_id','actor_hash','session_hash','expected_epoch')]
                        +[self._hash(row),row['expires_at'],now,now,action])
                    identity=row['id']
        except sqlite3.IntegrityError:
            raise InstallConflict('已有原还原继续请求，先查回原结果。') from None
        return self.get(identity,actor_digest=actor_digest,session_digest=session_digest)

    def _claim(self):
        with self.store._write() as db:
            row=db.execute("SELECT * FROM restore_resume_request WHERE status='queued' ORDER BY created_at,id LIMIT 1").fetchone()
            if row is None:return None
            row=self._authenticated(row);token=secrets.token_urlsafe(32)
            db.execute("UPDATE restore_resume_request SET status='running',epoch=epoch+1,token_hash=?,updated_at=? WHERE id=? AND status='queued'",
                [hashlib.sha256(token.encode()).hexdigest(),time.time(),row['id']])
            return dict(db.execute('SELECT * FROM restore_resume_request WHERE id=?',[row['id']]).fetchone()),token

    def _finish(self,row,token,status,error_code=''):
        if status not in ('failed','succeeded') or error_code not in ('','request_expired','original_state_changed','inspection_required'):
            raise ValueError('继续请求结束状态无效。')
        with self.store._write() as db:
            changed=db.execute('''UPDATE restore_resume_request SET status=?,error_code=?,token_hash=NULL,updated_at=?
                WHERE id=? AND status='running' AND epoch=? AND token_hash=?''',
                [status,error_code,time.time(),row['id'],row['epoch'],hashlib.sha256(token.encode()).hexdigest()]).rowcount
            if changed!=1:raise InstallConflict('原继续请求的执行代次已失效。')

    def _current(self,row,token,*,db=None):
        from contextlib import nullcontext
        with (self.store._write() if db is None else nullcontext(db)) as connection:
            current=connection.execute('SELECT * FROM restore_resume_request WHERE id=?',[row['id']]).fetchone()
        current=self._authenticated(current)
        if (current['status']!='running' or current['epoch']!=row['epoch']
                or current['input_hash']!=row['input_hash'] or not hmac.compare_digest(
                    current['token_hash'] or '',hashlib.sha256(token.encode()).hexdigest())):
            raise InstallConflict('原核对任务执行身份已失效。')

    def run_next(self):
        claimed=self._claim()
        if claimed is None:return None
        row,token=claimed
        if row['expires_at']<=time.time():
            status,error_code='failed','request_expired'
        else:
            try:
                state=self.restores.journal.get(row['restore_id'])
                expected_state,phase=self._state_for_action(row['action'])
                if state['state']!=expected_state or state['phase']!=phase or state['epoch']!=row['expected_epoch']:
                    status,error_code='failed','original_state_changed'
                elif row['action']=='start_local':
                    from .managed_local_application import run_application
                    return run_application(self,row,token)
                elif row['action']=='reconcile_activation':
                    result=self.activations.reconcile_verified(row['restore_id'],expected_epoch=row['expected_epoch'],
                        check_current=lambda **kw:self._current(row,token,**kw))
                    status,error_code=('succeeded','') if result['status']=='succeeded' else ('failed','inspection_required')
                else:
                    operation={'recover_finished':self.restores._recover_for_deployment,
                               'resume_created':self.restores._resume_for_deployment,
                               'reconcile_original':self.restores._reconcile_for_deployment}[row['action']]
                    result=operation(row['restore_id'],actor_digest=row['actor_hash'],
                        session_digest=row['session_hash'],expected_epoch=row['expected_epoch'])
                    status,error_code=('succeeded','') if result['status']=='awaiting_activation' else ('failed','inspection_required')
            except Exception:
                status,error_code='failed','inspection_required'
        self._finish(row,token,status,error_code)
        return self.get(row['id'],actor_digest=row['actor_hash'],session_digest=row['session_hash'])

    def interrupt_running(self):
        with self.store._write() as db:
            rows=db.execute("SELECT * FROM restore_resume_request WHERE status='running' AND action='start_local'").fetchall()
            for row in rows:
                row=self._authenticated(row)
                self.restores._authenticated(db.execute('SELECT * FROM restore_request WHERE id=?',[row['restore_id']]).fetchone())
                db.execute("""UPDATE maintenance_operation SET state='needs_recovery',phase='application_inspect_required',
                    epoch=epoch+1,token_hash=NULL,updated_at=? WHERE id=? AND state='running' AND phase='start_local_app'
                    AND epoch=? AND token_hash=?""",[time.time(),row['restore_id'],row['expected_epoch']+1,row['token_hash']])
            return db.execute("""UPDATE restore_resume_request SET status='needs_recovery',epoch=epoch+1,
                token_hash=NULL,error_code='controller_interrupted',updated_at=? WHERE status='running'""", [time.time()]).rowcount
