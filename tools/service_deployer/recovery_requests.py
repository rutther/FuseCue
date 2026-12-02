"""Bounded, encrypted agent work queue for long recovery operations.

Submission and polling never touch PG. The single OS-leased agent executes
jobs outside SQLite transactions; interrupted jobs require explicit retry of
the same encrypted request. ManagedRecovery owns SQL confirmation/fencing.
"""
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
import uuid

from .install_contract import uses_install_receipt
from .managed_recovery import ManagedRecovery
from .recovery_reviews import _digest
from .state import InstallConflict


def _encoded(value):return json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode()


class RecoveryRequests:
    def __init__(self,coordinator,*,engine=None):
        self.coordinator,self.store=coordinator,coordinator.store
        self.engine=engine or ManagedRecovery(coordinator)
        with self.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS recovery_request (
                id TEXT PRIMARY KEY,key_hash TEXT NOT NULL UNIQUE,operation_id TEXT NOT NULL,
                operation_epoch INTEGER NOT NULL,kind TEXT NOT NULL CHECK(kind IN ('review','confirm')),
                actor_hash TEXT NOT NULL,session_hash TEXT NOT NULL,input_hash TEXT NOT NULL,sealed_input BLOB NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('queued','running','needs_recovery','succeeded','failed')),
                epoch INTEGER NOT NULL DEFAULT 0,lease_hash TEXT,sealed_result BLOB,error_code TEXT NOT NULL DEFAULT '',
                expires_at REAL NOT NULL,created_at REAL NOT NULL,updated_at REAL NOT NULL)''')
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_active_recovery_request ON recovery_request(operation_id) WHERE status IN ('queued','running','needs_recovery')")

    def capability(self,operation_id):
        operation=self.store.get(operation_id)
        release=self.coordinator.releases.get(operation['plan'].get('release_digest'))
        supported=(operation['status']=='needs_recovery' and operation['plan'].get('database_mode')=='managed'
                   and release is not None and uses_install_receipt(release))
        return {'supported':bool(supported),'protocol':1,'asynchronous':True,'operation_id':operation['id'],
                'reason':'' if supported else 'original_state_or_signed_capability_unavailable'}

    @staticmethod
    def _bindings(actor_digest,session_digest):
        _digest(actor_digest);_digest(session_digest)

    @staticmethod
    def _key(request_key):
        if not isinstance(request_key,str) or not re.fullmatch('[A-Za-z0-9_.:-]{16,160}',request_key):
            raise ValueError('恢复请求幂等标识无效。')
        return hashlib.sha256(request_key.encode()).hexdigest()

    def _hash(self,body):return hmac.digest(self.coordinator.key,b'recovery-request-v1\0'+body,'sha256').hex()

    def _public(self,row):
        result=None
        if row['status']=='succeeded':
            try:
                value=json.loads(self.coordinator.cipher.decrypt(bytes(row['sealed_result'])))
                if (set(value)!={'id','input_hash','epoch','result'} or value['id']!=row['id']
                        or value['input_hash']!=row['input_hash'] or value['epoch']!=row['epoch']
                        or not isinstance(value['result'],dict)):raise ValueError()
                result=value['result']
            except Exception:raise InstallConflict('原恢复请求结果无法验证，未返回其他请求结果。') from None
        return {'id':row['id'],'operation_id':row['operation_id'],'kind':row['kind'],'status':row['status'],
                'epoch':row['epoch'],'error_code':row['error_code'],'result':result,
                'created_at':row['created_at'],'updated_at':row['updated_at']}

    def _bound_row(self,request_id,actor_digest,session_digest):
        self._bindings(actor_digest,session_digest)
        if not isinstance(request_id,str) or str(uuid.UUID(request_id))!=request_id:raise InstallConflict('恢复请求标识无效。')
        with self.store._write() as db:row=db.execute('SELECT * FROM recovery_request WHERE id=?',[request_id]).fetchone()
        if (row is None or not secrets.compare_digest(row['actor_hash'],actor_digest)
                or not secrets.compare_digest(row['session_hash'],session_digest)):
            raise InstallConflict('恢复请求不存在或不属于当前授权会话。')
        return dict(row)

    def get(self,request_id,*,actor_digest,session_digest):
        return self._public(self._bound_row(request_id,actor_digest,session_digest))

    def by_key(self,request_key,*,actor_digest,session_digest):
        self._bindings(actor_digest,session_digest);key=self._key(request_key)
        with self.store._write() as db:row=db.execute('SELECT id FROM recovery_request WHERE key_hash=?',[key]).fetchone()
        return self.get(row['id'],actor_digest=actor_digest,session_digest=session_digest) if row else None

    def _input(self,row):
        try:
            value=json.loads(self.coordinator.cipher.decrypt(bytes(row['sealed_input'])))
            body=value['input']
            if (set(value)!={'id','operation_epoch','input'} or value['id']!=row['id']
                    or value['operation_epoch']!=row['operation_epoch'] or not isinstance(body,dict)
                    or set(body)!={'operation_id','kind','actor_digest','session_digest','key_hash','values'}
                    or tuple(body[key] for key in ('operation_id','kind','actor_digest','session_digest','key_hash'))!=
                       tuple(row[key] for key in ('operation_id','kind','actor_hash','session_hash','key_hash'))
                    or not secrets.compare_digest(self._hash(_encoded(body)),row['input_hash'])):raise ValueError()
            return body
        except Exception:raise InstallConflict('原恢复请求私有输入无法验证，未执行或生成替代输入。') from None

    def _enqueue(self,request_key,operation_id,kind,values,binding,validate_new):
        self._bindings(**binding);key=self._key(request_key)
        body={'operation_id':operation_id,'kind':kind,**binding,'key_hash':key,'values':values}
        digest=self._hash(_encoded(body))
        with self.store._write() as db:old=db.execute('SELECT * FROM recovery_request WHERE key_hash=?',[key]).fetchone()
        if old:
            if not secrets.compare_digest(old['input_hash'],digest):raise InstallConflict('原幂等请求的操作、身份或输入不同，未覆盖。')
            return self._public(old)
        operation=validate_new()
        identity=str(uuid.uuid4());now=time.time()
        sealed=self.coordinator.cipher.encrypt(_encoded({'id':identity,'operation_epoch':operation['epoch'],'input':body}))
        try:
            with self.store._write() as db:
                old=db.execute('SELECT * FROM recovery_request WHERE key_hash=?',[key]).fetchone()
                if old:
                    if not secrets.compare_digest(old['input_hash'],digest):raise InstallConflict('原幂等请求输入不同。')
                    return self._public(old)
                current=db.execute('SELECT epoch,status FROM operation WHERE id=?',[operation_id]).fetchone()
                if current is None or (current['epoch'],current['status'])!=(operation['epoch'],operation['status']):
                    raise InstallConflict('提交期间原安装状态已变化。')
                if db.execute('SELECT count(*) FROM recovery_request WHERE operation_id=?',[operation_id]).fetchone()[0]>=256:
                    raise InstallConflict('原任务的恢复请求已达到限制。')
                db.execute("INSERT INTO recovery_request VALUES(?,?,?,?,?,?,?,?,?,'queued',0,NULL,NULL,'',?,?,?)",
                    [identity,key,operation_id,operation['epoch'],kind,binding['actor_digest'],binding['session_digest'],digest,sealed,now+300,now,now])
                row=db.execute('SELECT * FROM recovery_request WHERE id=?',[identity]).fetchone()
        except sqlite3.IntegrityError:raise InstallConflict('原任务已有恢复请求，请查回原进度，不会并行创建另一恢复。') from None
        return self._public(row)

    def submit_review(self,request_key,operation_id,*,actor_digest,session_digest):
        def validate():
            if not self.capability(operation_id)['supported']:raise InstallConflict('原状态或发行物不支持此恢复核对。')
            return self.store.get(operation_id)
        return self._enqueue(request_key,operation_id,'review',{},
            {'actor_digest':actor_digest,'session_digest':session_digest},validate)

    def submit_confirm(self,request_key,review_id,token,*,actor_digest,session_digest):
        binding={'actor_digest':actor_digest,'session_digest':session_digest}
        bound=self.engine.reviews.bound_review(review_id,token,**binding)
        return self._enqueue(request_key,bound['operation_id'],'confirm',{'review_id':review_id,'token':token},binding,
                             lambda:self.store.get(bound['operation_id']))

    def _claim(self):
        with self.store._write() as db:
            row=db.execute("SELECT * FROM recovery_request WHERE status='queued' ORDER BY created_at,id LIMIT 1").fetchone()
            if row is None:return None
            if row['expires_at']<=time.time():
                db.execute("UPDATE recovery_request SET status='failed',error_code='request_expired',updated_at=? WHERE id=?",[time.time(),row['id']])
                return dict(db.execute('SELECT * FROM recovery_request WHERE id=?',[row['id']]).fetchone()),None
            lease=secrets.token_urlsafe(32)
            db.execute("UPDATE recovery_request SET status='running',epoch=epoch+1,lease_hash=?,updated_at=? WHERE id=?",[hashlib.sha256(lease.encode()).hexdigest(),time.time(),row['id']])
            return dict(db.execute('SELECT * FROM recovery_request WHERE id=?',[row['id']]).fetchone()),lease

    def _finish(self,row,lease,*,result=None,error_code=''):
        sealed=None
        if result is not None:
            if not isinstance(result,dict):raise ValueError('恢复请求结果无效。')
            body=_encoded({'id':row['id'],'input_hash':row['input_hash'],'epoch':row['epoch'],'result':result})
            if len(body)>32768:raise ValueError('恢复请求结果超出限制。')
            sealed=self.coordinator.cipher.encrypt(body)
        if error_code not in ('','recovery_requires_check','review_expired'):raise ValueError('未知恢复结果代码。')
        status='failed' if error_code=='review_expired' else 'needs_recovery' if error_code else 'succeeded'
        with self.store._write() as db:
            changed=db.execute("""UPDATE recovery_request SET status=?,sealed_result=?,error_code=?,lease_hash=NULL,updated_at=?
                WHERE id=? AND status='running' AND epoch=? AND lease_hash=?""",
                [status,sealed,error_code,time.time(),row['id'],row['epoch'],hashlib.sha256(lease.encode()).hexdigest()]).rowcount
            if changed!=1:raise InstallConflict('旧恢复请求执行者不能覆盖新的状态。')

    def _unconfirmed_expired(self,row,body):
        if row['kind']!='confirm':return False
        with self.store._write() as db:
            review=db.execute('SELECT * FROM recovery_review WHERE id=?',[body['values']['review_id']]).fetchone()
        # No receipt ever granted: a stale confirmation cannot have authorized
        # an install-fence advance. Release this request, not a pending SQL
        # transition, so a fresh review remains possible.
        return bool(review and review['state']=='issued' and review['receipt'] is None and review['expires_at']<=time.time()
                    and (review['operation_id'],review['actor_hash'],review['session_hash'],review['token_hash'])==
                        (row['operation_id'],row['actor_hash'],row['session_hash'],hashlib.sha256(body['values']['token'].encode()).hexdigest()))

    def run_next(self):
        claimed=self._claim()
        if claimed is None:return None
        row,lease=claimed
        if lease is None:return self._public(row)
        body=None
        try:
            body=self._input(row);binding={key:body[key] for key in ('actor_digest','session_digest')}
            if row['kind']=='review':
                if self.store.get(row['operation_id'])['epoch']!=row['operation_epoch']:
                    raise InstallConflict('原任务代次已变化，请重新核对。')
                result=self.engine.review(row['operation_id'],**binding)
            else:result=self.engine.confirm(body['values']['review_id'],body['values']['token'],**binding)
        except Exception:
            code='review_expired' if body and self._unconfirmed_expired(row,body) else 'recovery_requires_check'
            self._finish(row,lease,error_code=code)
        else:self._finish(row,lease,result=result)
        return self.get(row['id'],actor_digest=row['actor_hash'],session_digest=row['session_hash'])

    def interrupt_running(self):
        """Agent startup ONLY, after obtaining the exclusive OS AgentLease."""
        with self.store._write() as db:
            return db.execute("UPDATE recovery_request SET status='needs_recovery',epoch=epoch+1,lease_hash=NULL,error_code='recovery_requires_check',updated_at=? WHERE status='running'",[time.time()]).rowcount

    def retry(self,request_id,*,actor_digest,session_digest):
        row=self._bound_row(request_id,actor_digest,session_digest);body=self._input(row)
        if row['status'] not in ('needs_recovery','failed'):return self._public(row)
        if self._unconfirmed_expired(row,body):
            with self.store._write() as db:
                changed=db.execute("UPDATE recovery_request SET status='failed',error_code='review_expired',updated_at=? WHERE id=? AND status=? AND epoch=?",
                                   [time.time(),row['id'],row['status'],row['epoch']]).rowcount
                if changed!=1:raise InstallConflict('恢复请求状态已变化。')
            return self.get(request_id,actor_digest=actor_digest,session_digest=session_digest)
        if row['kind']=='confirm':self.engine.reviews.bound_review(body['values']['review_id'],body['values']['token'],actor_digest=actor_digest,session_digest=session_digest)
        elif not self.capability(row['operation_id'])['supported'] or self.store.get(row['operation_id'])['epoch']!=row['operation_epoch']:
            raise InstallConflict('原核对任务或发行物已经变化。')
        try:
            with self.store._write() as db:
                changed=db.execute("""UPDATE recovery_request SET status='queued',sealed_result=NULL,lease_hash=NULL,error_code='',expires_at=?,updated_at=?
                    WHERE id=? AND status=? AND epoch=?""",[time.time()+300,time.time(),row['id'],row['status'],row['epoch']]).rowcount
                if changed!=1:raise InstallConflict('恢复请求状态已变化，未重排。')
        except sqlite3.IntegrityError:raise InstallConflict('原任务已有其他恢复请求。') from None
        return self.get(request_id,actor_digest=actor_digest,session_digest=session_digest)
