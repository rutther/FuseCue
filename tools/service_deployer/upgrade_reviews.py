"""Fast authenticated admission/readback; the root worker alone inspects IO.

Each fresh authorized review preserves the original upgrade. Interrupted
reviews are fenced and retained; they are never silently retried. Root closure
and this review's result commit together, so a lost reply needs only readback.
"""
import hashlib
import hmac
import json
import secrets
import sqlite3
import time
import uuid

from .application_versions import ApplicationVersion
from .backup_requests import BackupRequests,_encoded,_identity
from .state import InstallConflict


class UpgradeReviewRequests:
    def __init__(self,queue):
        self.queue,self.store=queue,queue.store
        with self.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS application_upgrade_review(
                id TEXT PRIMARY KEY,key_hash TEXT NOT NULL UNIQUE,upgrade_id TEXT NOT NULL,
                deployment_id TEXT NOT NULL,upgrade_hash TEXT NOT NULL,expected_epoch INTEGER NOT NULL,
                actor_hash TEXT NOT NULL,session_hash TEXT NOT NULL,created_at REAL NOT NULL,
                expires_at REAL NOT NULL,input_hash TEXT NOT NULL,status TEXT NOT NULL,
                epoch INTEGER NOT NULL DEFAULT 0,token_hash TEXT,error_code TEXT NOT NULL DEFAULT '',
                result_doc TEXT,result_hash TEXT,updated_at REAL NOT NULL)''')
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_active_upgrade_review ON application_upgrade_review(upgrade_id) WHERE status IN ('queued','running')")

    def _hash(self,row):
        return self.queue._mac(b'application-upgrade-review-input-v1\0',{key:row[key] for key in (
            'id','key_hash','upgrade_id','deployment_id','upgrade_hash','expected_epoch',
            'actor_hash','session_hash','created_at','expires_at')})

    def _authenticated(self,row):
        if row is None:raise InstallConflict('原升级核对请求不存在。')
        row=dict(row)
        if (not hmac.compare_digest(row['input_hash'],self._hash(row))
                or row['status'] not in ('queued','running','needs_recovery','failed','succeeded')):
            raise InstallConflict('原升级核对请求关联无法认证。')
        return row

    def _record(self,identity):
        with self.store._write() as db:
            return self._authenticated(db.execute('SELECT * FROM application_upgrade_review WHERE id=?',[_identity(identity)]).fetchone())

    def _parent(self,db,identity,deployment,actor,session,*,write=False):
        q=self.queue;BackupRequests._bindings(actor,session)
        parent=q._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[_identity(identity)]).fetchone())
        if parent['deployment_id']!=deployment:raise InstallConflict('原升级不属于此部署。')
        version=ApplicationVersion(**q._head(db,deployment)['version'])
        q.authorize(db,version,actor,session,write=write)
        return parent,version

    def _public(self,row,parent,actor,session):
        self._authenticated(row)
        if parent['input_hash']!=row['upgrade_hash']:raise InstallConflict('原升级合同发生变化。')
        result=None
        if row['result_doc'] is not None:
            if not hmac.compare_digest(row['result_hash'] or '',self.queue._mac(
                    b'application-upgrade-review-result-v1\0',{'input_hash':row['input_hash'],'result_doc':row['result_doc']})):
                raise InstallConflict('原核对完成结果无法认证。')
            result=json.loads(row['result_doc'])
            if parent['status']!='not_executed' or result!=self.queue._public(parent)['result']:
                raise InstallConflict('核对结果与原升级结束凭据不符。')
        if row['status']=='succeeded' and result is None:raise InstallConflict('原核对缺少完成结果。')
        return {key:row[key] for key in ('id','upgrade_id','deployment_id','expected_epoch','status','epoch',
            'error_code','created_at','expires_at','updated_at')}|{'result':result,
                'origin_current_session':(actor,session)==(row['actor_hash'],row['session_hash'])}

    def record(self,identity,deployment_id,*,actor_digest,session_digest):
        with self.store._write() as db:
            row=self._authenticated(db.execute('SELECT * FROM application_upgrade_review WHERE id=?',[_identity(identity)]).fetchone())
            if row['deployment_id']!=deployment_id:raise InstallConflict('核对记录不属于此部署。')
            parent,_=self._parent(db,row['upgrade_id'],deployment_id,actor_digest,session_digest)
        return self._public(row,parent,actor_digest,session_digest)

    def get(self,identity,*,actor_digest,session_digest):
        row=self._record(identity)
        if (row['actor_hash'],row['session_hash'])!=(actor_digest,session_digest):
            raise InstallConflict('原核对请求不属于当前授权会话；可按部署读取历史。')
        return self.record(identity,row['deployment_id'],actor_digest=actor_digest,session_digest=session_digest)

    def by_key(self,request_key,*,actor_digest,session_digest):
        BackupRequests._bindings(actor_digest,session_digest);key=BackupRequests._key(request_key)
        with self.store._write() as db:
            row=db.execute('SELECT id FROM application_upgrade_review WHERE key_hash=?',[key]).fetchone()
        return self.get(row['id'],actor_digest=actor_digest,session_digest=session_digest) if row else None

    def latest(self,upgrade_id,deployment_id,*,actor_digest,session_digest):
        with self.store._write() as db:
            self._parent(db,upgrade_id,deployment_id,actor_digest,session_digest)
            row=db.execute('SELECT id FROM application_upgrade_review WHERE upgrade_id=? ORDER BY rowid DESC LIMIT 1',[_identity(upgrade_id)]).fetchone()
        return self.record(row['id'],deployment_id,actor_digest=actor_digest,session_digest=session_digest) if row else None

    def capability(self,upgrade_id,deployment_id,*,actor_digest,session_digest):
        q=self.queue
        with self.store._write() as db:
            parent,version=self._parent(db,upgrade_id,deployment_id,actor_digest,session_digest,write=True)
            if parent['status']=='not_executed':
                q._public(parent)
                return {'supported':True,'asynchronous':True,'action':'read-original-result','expected_epoch':parent['epoch']}
            if (parent['status']!='needs_recovery'
                    or not callable(q.no_execution_inspector or getattr(q.backend,'inspect_no_execution',None))):
                return {'supported':False,'asynchronous':True,'reason':'resource_context_unavailable'}
            try:q.no_execution._state(db,parent['id'],parent['epoch'],actor_digest,session_digest)
            except InstallConflict:return {'supported':False,'asynchronous':True,'reason':'original_state_requires_inspection'}
        return {'supported':True,'asynchronous':True,'action':'inspect-and-finish-unexecuted','expected_epoch':parent['epoch']}

    def submit(self,request_key,upgrade_id,deployment_id,expected_epoch,*,actor_digest,session_digest,confirmation):
        if confirmation!='REVIEW UNEXECUTED UPGRADE' or type(expected_epoch) is not int or expected_epoch<1:
            raise ValueError('必须明确确认核对原升级和精确执行代次。')
        BackupRequests._bindings(actor_digest,session_digest)
        upgrade_id=_identity(upgrade_id);key=BackupRequests._key(request_key)
        previous=self.by_key(request_key,actor_digest=actor_digest,session_digest=session_digest)
        if previous is not None:
            if (previous['upgrade_id'],previous['deployment_id'],previous['expected_epoch'])!=(upgrade_id,deployment_id,expected_epoch):
                raise InstallConflict('原核对key已绑定不同部署、升级或代次。')
            return previous
        capability=self.capability(upgrade_id,deployment_id,actor_digest=actor_digest,session_digest=session_digest)
        if not capability['supported'] or capability['expected_epoch']!=expected_epoch:
            raise InstallConflict('原升级不在可提交核对的当前状态。')
        now=float(time.time());identity=str(uuid.uuid4())
        try:
            with self.store._write() as db:
                parent,version=self._parent(db,upgrade_id,deployment_id,actor_digest,session_digest,write=True)
                if self.queue.authority is not None:
                    self.queue.authority.require_intent(db,version,actor_digest,session_digest,
                        action='inspect',target_release=parent['target_release'],original_id=upgrade_id)
                if parent['epoch']!=expected_epoch or parent['status'] not in ('needs_recovery','not_executed'):
                    raise InstallConflict('提交前原升级状态已经变化。')
                if parent['status']=='needs_recovery':
                    self.queue.no_execution._state(db,upgrade_id,expected_epoch,actor_digest,session_digest)
                row={'id':identity,'key_hash':key,'upgrade_id':upgrade_id,'deployment_id':deployment_id,
                    'upgrade_hash':parent['input_hash'],'expected_epoch':expected_epoch,'actor_hash':actor_digest,
                    'session_hash':session_digest,'created_at':now,'expires_at':now+300}
                db.execute("""INSERT INTO application_upgrade_review VALUES(
                    ?,?,?,?,?,?,?,?,?,?,?,'queued',0,NULL,'',NULL,NULL,?)""",
                    [row[k] for k in ('id','key_hash','upgrade_id','deployment_id','upgrade_hash','expected_epoch',
                        'actor_hash','session_hash','created_at','expires_at')]+[self._hash(row),now])
        except sqlite3.IntegrityError:
            previous=self.by_key(request_key,actor_digest=actor_digest,session_digest=session_digest)
            if previous is not None and (previous['upgrade_id'],previous['deployment_id'],previous['expected_epoch'])==(upgrade_id,deployment_id,expected_epoch):return previous
            raise InstallConflict('已有原升级核对请求，请先查回原记录。') from None
        return self.get(identity,actor_digest=actor_digest,session_digest=session_digest)

    def _authority(self,db,row,token):
        actual=self._authenticated(db.execute('SELECT * FROM application_upgrade_review WHERE id=?',[row['id']]).fetchone())
        if (actual['status']!='running' or actual['epoch']!=row['epoch'] or actual['input_hash']!=row['input_hash']
                or not hmac.compare_digest(actual['token_hash'] or '',hashlib.sha256(token.encode()).hexdigest())):
            raise InstallConflict('原核对worker已失效，不能提交或覆盖结果。')

    def _complete(self,db,row,token,result):
        self._authority(db,row,token)
        parent=self.queue._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[row['upgrade_id']]).fetchone())
        if (parent['input_hash']!=row['upgrade_hash'] or parent['status']!='not_executed'
                or self.queue._public(parent)['result']!=result):
            raise InstallConflict('原升级尚无相同的认证结束结果。')
        document=_encoded(result).decode()
        digest=self.queue._mac(b'application-upgrade-review-result-v1\0',{'input_hash':row['input_hash'],'result_doc':document})
        db.execute("UPDATE application_upgrade_review SET status='succeeded',token_hash=NULL,result_doc=?,result_hash=?,error_code='',updated_at=? WHERE id=?",
            [document,digest,time.time(),row['id']])

    def run_next(self):
        q=self.queue
        with self.store._write() as db:
            row=db.execute("SELECT * FROM application_upgrade_review WHERE status='queued' ORDER BY rowid LIMIT 1").fetchone()
            if row is None:return None
            row=self._authenticated(row);token=secrets.token_urlsafe(32)
            db.execute("UPDATE application_upgrade_review SET status='running',epoch=epoch+1,token_hash=?,updated_at=? WHERE id=?",
                [hashlib.sha256(token.encode()).hexdigest(),time.time(),row['id']])
            row=self._authenticated(db.execute('SELECT * FROM application_upgrade_review WHERE id=?',[row['id']]).fetchone())
        error='inspection_required'
        try:
            if row['expires_at']<=time.time():error='request_expired';raise InstallConflict('核对请求已过期。')
            with self.store._write() as db:
                self._authority(db,row,token)
                parent,_=self._parent(db,row['upgrade_id'],row['deployment_id'],row['actor_hash'],row['session_hash'],write=True)
                if parent['input_hash']!=row['upgrade_hash']:
                    raise InstallConflict('原升级合同已变化，不能采用其他请求结果。')
                if parent['epoch']!=row['expected_epoch']:
                    # A previously committed root result is safe to read even
                    # when its ending transaction advanced the parent epoch.
                    if parent['status']!='not_executed':error='original_state_changed';raise InstallConflict('原升级代次已变化。')
                completed=q._public(parent)['result'] if parent['status']=='not_executed' else None
                if completed is not None:self._complete(db,row,token,completed)
            if completed is None:
                q.no_execution.finish(row['id'],row['upgrade_id'],expected_epoch=row['expected_epoch'],
                    actor_digest=row['actor_hash'],session_digest=row['session_hash'],confirmation='FINISH UNEXECUTED UPGRADE',
                    review_authority=lambda db:self._authority(db,row,token),
                    review_completed=lambda db,result:self._complete(db,row,token,result))
        except Exception:
            with self.store._write() as db:
                db.execute("""UPDATE application_upgrade_review SET status='failed',token_hash=NULL,error_code=?,updated_at=?
                    WHERE id=? AND status='running' AND epoch=? AND token_hash=?""",
                    [error,time.time(),row['id'],row['epoch'],hashlib.sha256(token.encode()).hexdigest()])
        # Worker-only result. Public get/record separately re-authorize reads.
        actual=self._record(row['id']);parent=q._record(row['upgrade_id'])
        return self._public(actual,parent,row['actor_hash'],row['session_hash'])

    def interrupt_running(self):
        with self.store._write() as db:
            return db.execute("""UPDATE application_upgrade_review SET status='needs_recovery',epoch=epoch+1,
                token_hash=NULL,error_code='controller_interrupted',updated_at=? WHERE status='running'""",[time.time()]).rowcount
