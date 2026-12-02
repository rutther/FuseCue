"""Durable, separately authorized local activation; no execution from RPC.

Restore creation and its receipt remain immutable. Unknown activation outcomes
retain their original request and CID; neither polls nor restart resubmit them.
"""
import hashlib
import hmac
import json
import math
import secrets
import sqlite3
import time
import uuid

from .backup_requests import BackupRequests, _encoded, _identity
from .state import InstallConflict


class RestoreActivationRequests:
    INPUT = ('id', 'key_hash', 'restore_id', 'installation_id', 'restore_hash', 'restore_result_hash',
             'service_operation_id', 'native_epoch', 'expected_epoch', 'actor_hash', 'session_hash',
             'adapter_hash', 'created_at', 'expires_at')

    def __init__(self, restores, adapter):
        self.restores, self.store, self.adapter = restores, restores.store, adapter
        with self.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS restore_activation_request(
                id TEXT PRIMARY KEY,key_hash TEXT NOT NULL UNIQUE,restore_id TEXT NOT NULL,
                installation_id TEXT NOT NULL,restore_hash TEXT NOT NULL,restore_result_hash TEXT NOT NULL,
                service_operation_id TEXT NOT NULL,native_epoch INTEGER NOT NULL,expected_epoch INTEGER NOT NULL,
                actor_hash TEXT NOT NULL,session_hash TEXT NOT NULL,adapter_hash TEXT NOT NULL,
                created_at REAL NOT NULL,expires_at REAL NOT NULL,input_hash TEXT NOT NULL,
                status TEXT NOT NULL,epoch INTEGER NOT NULL DEFAULT 0,token_hash TEXT,
                error_code TEXT NOT NULL DEFAULT '',updated_at REAL NOT NULL,
                job_doc TEXT,job_hash TEXT,container_id TEXT,result_doc TEXT,result_hash TEXT)''')
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_restore_activation ON restore_activation_request(restore_id) WHERE status IN ('queued','running','needs_recovery')")
            db.execute("CREATE INDEX IF NOT EXISTS queued_restore_activation ON restore_activation_request(created_at,id) WHERE status='queued'")
            db.execute('CREATE INDEX IF NOT EXISTS restore_activation_history ON restore_activation_request(restore_id,created_at DESC,id DESC)')

    def _hash(self, body):
        return hmac.digest(self.restores.coordinator.key, b'restore-local-activation-v1\0' + _encoded(body), 'sha256').hex()

    def _authenticated(self, row):
        if row is None or not hmac.compare_digest(self._hash({k:row[k] for k in self.INPUT}), row['input_hash']):
            raise InstallConflict('本地启用请求关联无法验证。')
        return dict(row)

    def _origin(self, row):
        origin = self.restores._record(row['restore_id'])
        if (origin['installation_id'] != row['installation_id'] or origin['input_hash'] != row['restore_hash']
                or origin['result_hash'] != row['restore_result_hash'] or origin['adapter_hash'] != row['adapter_hash']):
            raise InstallConflict('原还原凭据已变化，未执行本地启用。')
        self.restores.record(row['restore_id'], row['installation_id'],
            actor_digest=row['actor_hash'], session_digest=row['session_hash'])
        return origin

    @staticmethod
    def _checked_result(row, value):
        if (not isinstance(value, dict) or set(value) != {'id','kind','state','phase','epoch','updated_at'}
                or value['id'] != row['service_operation_id'] or value['kind'] != 'restore'
                or value['state'] != 'succeeded' or value['phase'] != 'complete'
                or type(value['epoch']) is not int or value['epoch'] != row['native_epoch'] + 1
                or type(value['updated_at']) not in (int,float) or not math.isfinite(value['updated_at'])):
            raise InstallConflict('本地启用结果尚未绑定原维护任务的精确下一代次。')
        return value

    def _public(self, row):
        row = self._authenticated(row); self._origin(row)
        root = self.restores.journal.get(row['restore_id'])
        result = None
        if row['result_doc'] is not None:
            if not hmac.compare_digest(self._hash({'input_hash':row['input_hash'],'result_doc':row['result_doc']}), row['result_hash'] or ''):
                raise InstallConflict('本地启用完成凭据无法验证。')
            result = self._checked_result(row, json.loads(row['result_doc']))
        if row['status'] == 'succeeded' and (result is None or root['epoch'] < row['expected_epoch']+1):
            raise InstallConflict('本地启用缺少原完成凭据或执行代次。')
        return {k:row[k] for k in ('id','restore_id','installation_id','service_operation_id','native_epoch',
            'expected_epoch','status','epoch','error_code','created_at','expires_at','updated_at')} | {
            'root_state':root['state'],'root_epoch':root['epoch'],'result':result,
            'local_enabled':row['status']=='succeeded','channels_changed':False}

    def get(self, identity, *, actor_digest, session_digest):
        BackupRequests._bindings(actor_digest, session_digest)
        with self.store._write() as db:
            row = db.execute('SELECT * FROM restore_activation_request WHERE id=?', [_identity(identity)]).fetchone()
        row = self._authenticated(row)
        if not hmac.compare_digest(row['actor_hash'],actor_digest) or not hmac.compare_digest(row['session_hash'],session_digest):
            raise InstallConflict('启用请求不属于当前部署会话。')
        return self._public(row)

    def by_key(self, request_key, *, actor_digest, session_digest):
        BackupRequests._bindings(actor_digest,session_digest)
        with self.store._write() as db:
            row = db.execute('SELECT id FROM restore_activation_request WHERE key_hash=?', [BackupRequests._key(request_key)]).fetchone()
        return self.get(row['id'],actor_digest=actor_digest,session_digest=session_digest) if row else None

    def latest(self, restore_id, installation_id, *, actor_digest, session_digest):
        self.restores.record(restore_id,installation_id,actor_digest=actor_digest,session_digest=session_digest)
        with self.store._write() as db:
            row = db.execute('SELECT * FROM restore_activation_request WHERE restore_id=? ORDER BY created_at DESC,id DESC LIMIT 1', [restore_id]).fetchone()
        if row is None:return None
        row = self._authenticated(row)
        return {**self._public(row),'origin_current_session':row['actor_hash']==actor_digest and row['session_hash']==session_digest}

    def capability(self, restore_id, installation_id, *, actor_digest, session_digest):
        record = self.restores.record(restore_id,installation_id,actor_digest=actor_digest,session_digest=session_digest)
        origin = self.restores._record(restore_id)
        supported = bool(record['status']=='awaiting_activation' and origin['result_doc'] is not None
                         and self.adapter is not None and self.adapter.supported(origin))
        with self.store._write() as db:
            active = db.execute("SELECT status FROM restore_activation_request WHERE restore_id=? AND status IN ('queued','running','needs_recovery')", [restore_id]).fetchone()
        return {'protocol':1,'asynchronous':True,'restore_id':restore_id,'installation_id':installation_id,
                'supported':supported and active is None,'root_epoch':record['epoch'],
                'reconcile_supported':bool(record['status']=='needs_recovery' and record['phase']=='activation_inspect_required'
                    and active is not None and active['status']=='needs_recovery' and callable(getattr(self.adapter,'reconcile',None))),
                'reason':'' if supported and active is None else 'original_state_or_release_unavailable'}

    def submit(self, request_key, restore_id, installation_id, expected_epoch, *, actor_digest, session_digest, confirmation):
        if confirmation != 'ENABLE LOCAL USE ONLY' or type(expected_epoch) is not int or not 1 <= expected_epoch < 2**63 - 1:
            raise ValueError('必须明确确认本地使用及原还原代次，不会启用渠道或切流。')
        self.restores.record(restore_id,installation_id,actor_digest=actor_digest,session_digest=session_digest)
        old = self.by_key(request_key,actor_digest=actor_digest,session_digest=session_digest)
        if old is not None:
            if (old['restore_id'],old['installation_id'],old['expected_epoch']) != (restore_id,installation_id,expected_epoch):
                raise InstallConflict('原幂等标识属于不同启用目标或代次。')
            return old
        if not self.capability(restore_id,installation_id,actor_digest=actor_digest,session_digest=session_digest)['supported']:
            raise InstallConflict('原还原、发行能力或现有启用任务尚不允许新请求。')
        origin = self.restores._record(restore_id)
        native = self.restores._checked_result(origin,json.loads(origin['result_doc']))['operation']
        now = time.time()
        row = dict(id=str(uuid.uuid4()),key_hash=BackupRequests._key(request_key),restore_id=restore_id,
            installation_id=installation_id,restore_hash=origin['input_hash'],restore_result_hash=origin['result_hash'],
            service_operation_id=native['id'],native_epoch=native['epoch'],expected_epoch=expected_epoch,
            actor_hash=actor_digest,session_hash=session_digest,adapter_hash=origin['adapter_hash'],created_at=now,expires_at=now+300)
        row['input_hash'] = self._hash(row)
        try:
            with self.store._write() as db:
                current = self.restores._authenticated(db.execute('SELECT * FROM restore_request WHERE id=?',[restore_id]).fetchone())
                state = db.execute('SELECT state,epoch FROM maintenance_operation WHERE id=?',[restore_id]).fetchone()
                if current['input_hash']!=row['restore_hash'] or current['result_hash']!=row['restore_result_hash'] or tuple(state)!=('awaiting_activation',expected_epoch):
                    raise InstallConflict('原还原凭据或待启用代次已变化。')
                columns = (*self.INPUT,'input_hash','status','updated_at')
                db.execute('INSERT INTO restore_activation_request('+','.join(columns)+') VALUES('+','.join('?' for _ in columns)+')',
                           [row[k] for k in (*self.INPUT,'input_hash')]+['queued',now])
        except sqlite3.IntegrityError:
            existing = self.by_key(request_key,actor_digest=actor_digest,session_digest=session_digest)
            if existing is not None and (existing['restore_id'],existing['installation_id'],existing['expected_epoch'])==(restore_id,installation_id,expected_epoch):return existing
            raise InstallConflict('原还原已有未核对的启用请求。') from None
        return self.get(row['id'],actor_digest=actor_digest,session_digest=session_digest)

    def _claim(self):
        with self.store._write() as db:
            row = db.execute("SELECT * FROM restore_activation_request WHERE status='queued' ORDER BY created_at,id LIMIT 1").fetchone()
            if row is None:return None
            row = self._authenticated(row); token = secrets.token_urlsafe(32)
            db.execute("UPDATE restore_activation_request SET status='running',epoch=epoch+1,token_hash=?,updated_at=? WHERE id=? AND status='queued'",
                       [hashlib.sha256(token.encode()).hexdigest(),time.time(),row['id']])
            return self._authenticated(db.execute('SELECT * FROM restore_activation_request WHERE id=?',[row['id']]).fetchone()),token

    def _current(self, db, row, token):
        current = self._authenticated(db.execute('SELECT * FROM restore_activation_request WHERE id=?',[row['id']]).fetchone())
        if (current['status']!='running' or current['epoch']!=row['epoch'] or current['input_hash']!=row['input_hash']
                or not hmac.compare_digest(current['token_hash'] or '',hashlib.sha256(token.encode()).hexdigest())):
            raise InstallConflict('原启用请求执行身份已失效。')
        original = self.restores._authenticated(db.execute('SELECT * FROM restore_request WHERE id=?',[row['restore_id']]).fetchone())
        if original['input_hash']!=row['restore_hash'] or original['result_hash']!=row['restore_result_hash']:
            raise InstallConflict('原恢复完成凭据已变化。')
        return current

    def _finish(self, execution, result, error_code=''):
        row,token = execution.row,execution.token
        result = self._checked_result(row,result) if result is not None else None
        with self.store._write() as db:
            current = self._current(db,row,token)
            execution._root(db)
            if result is not None and (not execution.claimed or current['container_id'] is None or current['job_doc'] is None):
                raise InstallConflict('启用完成缺少原执行及持久子任务身份。')
            status = 'succeeded' if result is not None else 'needs_recovery' if execution.claimed else 'failed'
            if execution.claimed:
                db.execute("UPDATE maintenance_operation SET state=?,phase=?,token_hash=NULL,updated_at=? WHERE id=?",
                    ['awaiting_cutover' if result is not None else 'needs_recovery',
                     'local_enabled' if result is not None else 'activation_inspect_required',time.time(),row['restore_id']])
            document = _encoded(result).decode() if result is not None else None
            db.execute('''UPDATE restore_activation_request SET status=?,error_code=?,token_hash=NULL,updated_at=?,result_doc=?,result_hash=? WHERE id=?''',
                [status,error_code,time.time(),document,self._hash({'input_hash':row['input_hash'],'result_doc':document}) if document else None,row['id']])

    def run_next(self):
        with self.restores.coordinator.exclusive_operation() as permit:
            claimed = self._claim()
            if claimed is None:return None
            row,token = claimed; execution = ActivationExecution(self,row,token,permit)
            result = None; error = 'inspection_required'
            try:
                self._origin(row); execution.check()
                if row['expires_at']<=time.time():error='request_expired'
                elif self.adapter is not None and self.adapter.supported(self.restores._record(row['restore_id'])):
                    result = self._checked_result(row,self.adapter.activate(row,permit=permit,execution=execution)); error=''
            except Exception:
                result = None
            self._finish(execution,result,error)
            return self.get(row['id'],actor_digest=row['actor_hash'],session_digest=row['session_hash'])

    def interrupt_running(self):
        with self.store._write() as db:
            rows = db.execute("SELECT * FROM restore_activation_request WHERE status='running'").fetchall()
            for row in rows:
                row=self._authenticated(row)
                original=self.restores._authenticated(db.execute('SELECT * FROM restore_request WHERE id=?',[row['restore_id']]).fetchone())
                if original['input_hash']!=row['restore_hash'] or original['result_hash']!=row['restore_result_hash']:
                    raise InstallConflict('中断启用的原恢复关联无法验证。')
                db.execute("""UPDATE maintenance_operation SET state='needs_recovery',phase='activation_inspect_required',
                    epoch=epoch+1,token_hash=NULL,updated_at=? WHERE id=? AND state='running' AND phase='activate_local_writes'
                    AND epoch=? AND token_hash=?""",[time.time(),row['restore_id'],row['expected_epoch']+1,row['token_hash']])
            return db.execute("""UPDATE restore_activation_request SET status='needs_recovery',epoch=epoch+1,token_hash=NULL,
                error_code='controller_interrupted',updated_at=? WHERE status='running'""",[time.time()]).rowcount

    def reconcile_verified(self,restore_id,*,expected_epoch,check_current):
        """Worker-only readback of the original child. Never starts any process."""
        if type(expected_epoch) is not int or expected_epoch<1 or not callable(check_current):
            raise ValueError('原启用核对代次或执行授权无效。')
        with self.restores.coordinator.exclusive_operation() as permit:
            with self.store._write() as db:
                found=db.execute("SELECT * FROM restore_activation_request WHERE restore_id=? AND status='needs_recovery'",[_identity(restore_id)]).fetchone()
            row=self._authenticated(found);self._origin(row)
            def current(*,db=None):
                from contextlib import nullcontext
                permit.check(self.store)
                with (self.store._write() if db is None else nullcontext(db)) as connection:
                    check_current(db=connection)
                    actual=self._authenticated(connection.execute('SELECT * FROM restore_activation_request WHERE id=?',[row['id']]).fetchone())
                    origin=self.restores._authenticated(connection.execute('SELECT * FROM restore_request WHERE id=?',[restore_id]).fetchone())
                    state=connection.execute('SELECT state,phase,epoch FROM maintenance_operation WHERE id=?',[restore_id]).fetchone()
                if (actual['status']!='needs_recovery' or actual['epoch']!=row['epoch'] or actual['input_hash']!=row['input_hash']
                        or origin['input_hash']!=row['restore_hash'] or origin['result_hash']!=row['restore_result_hash']
                        or tuple(state or ())!=('needs_recovery','activation_inspect_required',expected_epoch)):
                    raise InstallConflict('原启用核对状态或代次已变化。')
            current()
            reader=getattr(self.adapter,'reconcile',None)
            if not callable(reader):raise InstallConflict('原启用执行器尚不支持结果查回。')
            result=self._checked_result(row,reader(row,permit=permit,check_current=current))
            current();document=_encoded(result).decode()
            with self.store._write() as db:
                # Check the current follow-up lease and both original generations
                # within the same store transaction as the state transition.
                current(db=db)
                db.execute("UPDATE maintenance_operation SET state='awaiting_cutover',phase='local_enabled',epoch=epoch+1,token_hash=NULL,updated_at=? WHERE id=?",
                    [time.time(),restore_id])
                db.execute("UPDATE restore_activation_request SET status='succeeded',token_hash=NULL,error_code='',updated_at=?,result_doc=?,result_hash=? WHERE id=?",
                    [time.time(),document,self._hash({'input_hash':row['input_hash'],'result_doc':document}),row['id']])
            with self.store._write() as db:
                finished=db.execute('SELECT * FROM restore_activation_request WHERE id=?',[row['id']]).fetchone()
            return self._public(finished)


class ActivationExecution:
    """Private worker lease and persist-before-start callbacks, never RPC."""
    def __init__(self, queue, row, token, permit):
        self.queue,self.row,self.token,self.permit,self.claimed = queue,row,token,permit,False
        self.contract_hash = queue._hash({'input_hash':row['input_hash'],'purpose':'activate_local'})

    def _root(self, db):
        self.permit.check(self.queue.store)
        state = db.execute('SELECT * FROM maintenance_operation WHERE id=?',[self.row['restore_id']]).fetchone()
        expected = ('running',self.row['expected_epoch']+1) if self.claimed else ('awaiting_activation',self.row['expected_epoch'])
        if (state is None or (state['state'],state['epoch'])!=expected or state['kind']!='restore'
                or (self.claimed and (state['phase']!='activate_local_writes' or not hmac.compare_digest(
                    state['token_hash'] or '',hashlib.sha256(self.token.encode()).hexdigest())))):
            raise InstallConflict('原恢复启用代次或维护边界已变化。')

    def check(self):
        with self.queue.store._write() as db:
            self.queue._current(db,self.row,self.token);self._root(db)

    def current(self):
        self.check()

    def claim(self):
        if self.claimed:raise InstallConflict('原启用已开始，不重复接管。')
        with self.queue.store._write() as db:
            self.queue._current(db,self.row,self.token);self._root(db)
            if self.row['expires_at']<=time.time():raise InstallConflict('原启用确认已过期。')
            db.execute("""UPDATE maintenance_operation SET state='running',phase='activate_local_writes',epoch=epoch+1,
                token_hash=?,updated_at=? WHERE id=?""",[hashlib.sha256(self.token.encode()).hexdigest(),time.time(),self.row['restore_id']])
        self.claimed = True

    def intent(self, *, name, image, contract_hash):
        if not self.claimed:raise InstallConflict('尚未授权开始启用。')
        original = self.queue._origin(self.row);target=json.loads(original['target_doc'])
        expected_name='siteos-cv-job-'+hashlib.sha256((self.row['restore_id']+':activate_local').encode()).hexdigest()[:24]
        expected_image=self.queue.restores.adapter.profiles[target['database_connection']]['service_image']
        if name!=expected_name or image!=expected_image or contract_hash!=self.contract_hash:
            raise ValueError('固定启用子任务不属于原槽位、发行和执行合同。')
        document=_encoded({'name':name,'image':image,'contract_hash':contract_hash,'execution_epoch':self.row['epoch']}).decode()
        fingerprint=self.queue._hash({'input_hash':self.row['input_hash'],'job_doc':document})
        with self.queue.store._write() as db:
            current=self.queue._current(db,self.row,self.token);self._root(db)
            if current['job_doc'] is not None and (current['job_doc']!=document or current['job_hash']!=fingerprint):
                raise InstallConflict('原启用子任务意图不能替换。')
            db.execute('UPDATE restore_activation_request SET job_doc=?,job_hash=? WHERE id=?',[document,fingerprint,self.row['id']])

    def observe(self, identity):
        import re
        if not isinstance(identity,str) or not re.fullmatch('[a-f0-9]{64}',identity):raise ValueError('实际启用子任务ID无效。')
        with self.queue.store._write() as db:
            current=self.queue._current(db,self.row,self.token);self._root(db)
            if (not self.claimed or current['job_doc'] is None or not hmac.compare_digest(current['job_hash'] or '',
                    self.queue._hash({'input_hash':self.row['input_hash'],'job_doc':current['job_doc']}))
                    or current['container_id'] not in (None,identity)):
                raise InstallConflict('启用子任务必须先记原意图，实际ID不得替换。')
            db.execute('UPDATE restore_activation_request SET container_id=? WHERE id=?',[identity,self.row['id']])
