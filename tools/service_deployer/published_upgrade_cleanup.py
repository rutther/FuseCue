"""Bounded normal-publication cleanup queue; never replays an upgrade.

The original signed publication/capacity receipt stays authoritative. Queued
expiry is admission only; running work is fenced by the OS-leased agent's
startup hook, not a clock. Physical verification belongs to a private driver.
"""
from dataclasses import dataclass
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
from .capacity import CapacityError
from .current_deployment import current_deployment_components

ADMISSION=300
INPUT=('id','key_hash','upgrade_id','deployment_id','upgrade_hash','expected_head','expected_epoch',
       'actor_hash','session_hash','created_at','expires_at')
STATES=frozenset(('queued','running','succeeded','needs_recovery','expired','rejected'))


class PublishedUpgradeCleanupRequests:
    def __init__(self,queue):
        from .application_upgrades import ApplicationUpgradeRequests
        if not isinstance(queue,ApplicationUpgradeRequests):raise ValueError('收尾需要原升级队列。')
        self.queue,self.store,self.driver=queue,queue.store,None
        with self.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS application_upgrade_cleanup(
                id TEXT PRIMARY KEY,key_hash TEXT NOT NULL UNIQUE,upgrade_id TEXT NOT NULL,
                deployment_id TEXT NOT NULL,upgrade_hash TEXT NOT NULL,expected_head TEXT NOT NULL,
                expected_epoch INTEGER NOT NULL,actor_hash TEXT NOT NULL,session_hash TEXT NOT NULL,
                created_at REAL NOT NULL,expires_at REAL NOT NULL,input_hash TEXT NOT NULL,
                status TEXT NOT NULL,epoch INTEGER NOT NULL DEFAULT 0,token_hash TEXT,
                result_doc TEXT,result_hash TEXT,error_code TEXT NOT NULL DEFAULT '')''')
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_pending_published_cleanup ON application_upgrade_cleanup(upgrade_id) WHERE status IN ('queued','running')")
            db.execute('''CREATE TABLE IF NOT EXISTS application_upgrade_published_write(
                writer_id TEXT NOT NULL,step TEXT NOT NULL,document TEXT NOT NULL,
                authentication TEXT NOT NULL,PRIMARY KEY(writer_id,step))''')
            db.execute('''CREATE TABLE IF NOT EXISTS application_upgrade_business_discovery(
                upgrade_id TEXT NOT NULL,step TEXT NOT NULL,document TEXT NOT NULL,
                authentication TEXT NOT NULL,PRIMARY KEY(upgrade_id,step))''')

    def _mac(self,kind,value):return self.queue._mac(b'published-upgrade-cleanup-'+kind+b'-v1\0',value)

    def _row(self,db,identity):
        raw=db.execute('SELECT * FROM application_upgrade_cleanup WHERE id=?',[_identity(identity)]).fetchone()
        if raw is None:raise InstallConflict('原升级收尾请求不存在。')
        row=dict(raw)
        if (not hmac.compare_digest(row['input_hash'],self._mac(b'input',{k:row[k] for k in INPUT}))
                or row['status'] not in STATES):raise InstallConflict('原升级收尾请求无法认证。')
        return row

    def _parent(self,db,identity,deployment,actor,session,*,write=False):
        BackupRequests._bindings(actor,session);q=self.queue
        parent=q._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[_identity(identity)]).fetchone())
        if parent['deployment_id']!=deployment:raise InstallConflict('原升级不属于所选部署。')
        head=q._head(db,deployment);version=ApplicationVersion(**head['version'])
        q.authorize(db,version,actor,session,write=write)
        return parent,head,version

    def _completed(self,db,parent):
        q=self.queue;value=q._capacity_document(parent)
        if parent['status']!='succeeded' or value is None or value['state']!='released':return None
        q._require_business_ready(db,parent)
        result=q._public(parent)['result'];completion=value['completion']
        if completion['published_head']!=result['head_fingerprint']:
            raise InstallConflict('原收尾完成凭据没有绑定已发布版本。')
        if q.coordinator.capacity is None or not q.coordinator.capacity.completed(
                parent['id'],parent['deployment_id'],epoch=q._capacity_epoch(db,parent)):
            raise InstallConflict('原收尾完成凭据与主机账本不一致。')
        return {'upgrade_id':parent['id'],'head_fingerprint':completion['published_head'],'completion_id':completion['id']}

    def _state(self,db,parent,head,version,actor,session):
        q=self.queue;capacity=q._capacity_document(parent)
        if (parent['status']!='succeeded' or capacity is None or capacity['state']!='held'
                or version.generation_id!=parent['id']
                or q._public(parent)['result']['head_fingerprint']!=head['fingerprint']):
            raise InstallConflict('原发布不是当前待收尾版本，未操作历史维护。')
        root=db.execute('SELECT state,phase,epoch,token_hash FROM maintenance_operation WHERE id=?',
            [version.restore_id or parent['id']]).fetchone()
        if root is None or tuple(root)!=('awaiting_cutover' if version.restore_id else 'needs_recovery',
                'upgrade_cleanup_pending',version.root_epoch,None):
            raise InstallConflict('当前维护不属于该原升级收尾。')
        q.authorize(db,version,actor,session,write=True)
        if q.authority is not None:
            q.authority.require_intent(db,version,actor,session,action='cleanup',
                target_release=version.release_digest,original_id=parent['id'])
        from .published_business_steps import business_ready
        if not business_ready(q,db,parent):
            if q.authority is None:raise PermissionError('恢复原业务需要独立维护授权。')
            q.authority.require_intent(db,version,actor,session,action='restore_business',
                target_release=version.release_digest,original_id=parent['id'])
        return root['epoch']

    def _public(self,db,row,parent):
        if parent['input_hash']!=row['upgrade_hash']:raise InstallConflict('原升级收尾合同发生变化。')
        result=None
        if row['result_doc'] is not None:
            if not hmac.compare_digest(row['result_hash'] or '',self._mac(b'result',{
                    'input_hash':row['input_hash'],'result_doc':row['result_doc']})):
                raise InstallConflict('原升级收尾结果无法认证。')
            result=json.loads(row['result_doc'])
            if result!=self._completed(db,parent) or result['head_fingerprint']!=row['expected_head']:
                raise InstallConflict('原升级收尾缺少对应完成凭据。')
        if (row['status']=='succeeded')!=(result is not None):raise InstallConflict('收尾状态与完成凭据矛盾。')
        return {k:row[k] for k in ('id','upgrade_id','deployment_id','expected_head','expected_epoch',
            'status','epoch','created_at','expires_at','error_code')}|{'result':result}

    def get(self,identity,deployment_id,*,actor_digest,session_digest):
        with self.store._write() as db:
            row=self._row(db,identity)
            if row['deployment_id']!=deployment_id:raise InstallConflict('收尾请求不属于所选部署。')
            parent,_,_=self._parent(db,row['upgrade_id'],deployment_id,actor_digest,session_digest)
            return self._public(db,row,parent)

    def by_key(self,key,upgrade_id,deployment_id,*,actor_digest,session_digest):
        BackupRequests._bindings(actor_digest,session_digest)
        with self.store._write() as db:
            parent,_,_=self._parent(db,upgrade_id,deployment_id,actor_digest,session_digest)
            return self._same_key(db,key,parent,deployment_id,actor_digest,session_digest)

    def _same_key(self,db,key,parent,deployment,actor,session):
        raw=db.execute('SELECT id FROM application_upgrade_cleanup WHERE key_hash=?',[BackupRequests._key(key)]).fetchone()
        if raw is None:return None
        row=self._row(db,raw['id'])
        if (row['upgrade_id'],row['deployment_id'],row['actor_hash'],row['session_hash'])!=(parent['id'],deployment,actor,session):
            raise InstallConflict('提交key已用于其他授权或原升级。')
        return self._public(db,row,parent)

    def status(self,upgrade_id,deployment_id,*,actor_digest,session_digest):
        with self.store._write() as db:
            parent,head,version=self._parent(db,upgrade_id,deployment_id,actor_digest,session_digest)
            raw=db.execute('SELECT id FROM application_upgrade_cleanup WHERE upgrade_id=? ORDER BY rowid DESC LIMIT 1',[upgrade_id]).fetchone()
            latest=self._public(db,self._row(db,raw['id']),parent) if raw else None
            expired=bool(latest and latest['status']=='queued' and time.time()>=latest['expires_at'])
            pending=bool(latest and (latest['status']=='running' or latest['status']=='queued' and not expired))
            result={'upgrade_id':upgrade_id,'deployment_id':deployment_id,'latest':latest,'pending':pending,
                'supported':False,'expected_epoch':None,'reason':'not_applicable','completion':None,'admission_expired':expired,
                'business_pending':False}
            completed=self._completed(db,parent)
            if completed is not None:result.update(reason='complete',completion=completed);return result
            if parent['status']!='succeeded' or not self.queue._maintenance_pending(parent):return result
            from .published_business_steps import business_ready
            try:result['business_pending']=not business_ready(self.queue,db,parent)
            except ValueError:result['reason']='original_inspection_required';return result
            if pending:result['reason']='pending';return result
            if self.driver is None:result['reason']='executor_unavailable';return result
            try:
                epoch=self._state(db,parent,head,version,actor_digest,session_digest)
                result.update(supported=True,expected_epoch=epoch,reason='available')
            except PermissionError:result['reason']='authorization_required'
            except ValueError:result['reason']='original_inspection_required'
            return result

    def _expire(self,db):
        rows=db.execute("SELECT id FROM application_upgrade_cleanup WHERE status='queued'").fetchall()
        for raw in rows:
            row=self._row(db,raw['id'])
            if time.time()>=row['expires_at']:
                db.execute("UPDATE application_upgrade_cleanup SET status='expired' WHERE id=?",[row['id']])

    def submit(self,key,upgrade_id,deployment_id,*,expected_epoch,confirmation,actor_digest,session_digest):
        found=self.by_key(key,upgrade_id,deployment_id,actor_digest=actor_digest,session_digest=session_digest)
        if found is not None:return found
        if (self.driver is None or confirmation!='FINISH PUBLISHED UPGRADE'
                or type(expected_epoch) is not int or expected_epoch<1):raise ValueError('原发布收尾未开放或确认无效。')
        with self.store._write() as db:
            parent,_,_=self._parent(db,upgrade_id,deployment_id,actor_digest,session_digest)
            found=self._same_key(db,key,parent,deployment_id,actor_digest,session_digest)
            if found is not None:return found
            self._expire(db)
            parent,head,version=self._parent(db,upgrade_id,deployment_id,actor_digest,session_digest,write=True)
            epoch=self._state(db,parent,head,version,actor_digest,session_digest)
            if epoch!=expected_epoch:raise InstallConflict('原发布维护代次已变化。')
            now=time.time();row={'id':str(uuid.uuid4()),'key_hash':BackupRequests._key(key),'upgrade_id':upgrade_id,
                'deployment_id':deployment_id,'upgrade_hash':parent['input_hash'],'expected_head':head['fingerprint'],
                'expected_epoch':epoch,'actor_hash':actor_digest,'session_hash':session_digest,'created_at':now,'expires_at':now+ADMISSION}
            row['input_hash']=self._mac(b'input',row)
            try:
                db.execute('INSERT INTO application_upgrade_cleanup('+','.join((*INPUT,'input_hash','status'))+') VALUES('+','.join('?' for _ in range(len(INPUT)+2))+')',
                    [*(row[k] for k in INPUT),row['input_hash'],'queued'])
            except sqlite3.IntegrityError:
                raise InstallConflict('此原升级已有待处理收尾，或提交key已被使用。') from None
            return self._public(db,self._row(db,row['id']),parent)

    def _receipt(self,db,row,parent):
        if parent['input_hash']!=row['upgrade_hash']:raise InstallConflict('原升级收尾合同发生变化。')
        proof=self._completed(db,parent)
        if proof is None or proof['head_fingerprint']!=row['expected_head']:return False
        doc=_encoded(proof).decode()
        db.execute("UPDATE application_upgrade_cleanup SET status='succeeded',token_hash=NULL,error_code='',result_doc=?,result_hash=? WHERE id=?",
            [doc,self._mac(b'result',{'input_hash':row['input_hash'],'result_doc':doc}),row['id']])
        return True

    def interrupt_running(self):
        with self.store._write() as db:
            ids=[r[0] for r in db.execute("SELECT id FROM application_upgrade_cleanup WHERE status='running'")]
            for identity in ids:
                row=self._row(db,identity)
                parent=self.queue._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[row['upgrade_id']]).fetchone())
                if not self._receipt(db,row,parent):
                    db.execute("UPDATE application_upgrade_cleanup SET status='needs_recovery',epoch=epoch+1,token_hash=NULL,error_code='controller_interrupted' WHERE id=?",[identity])
            return len(ids)

    def run_next(self):
        if self.driver is None:return None
        q=self.queue
        with q.coordinator.exclusive_operation() as permit:
            with self.store._write() as db:
                self._expire(db)
                raw=db.execute("SELECT id FROM application_upgrade_cleanup WHERE status='queued' ORDER BY rowid LIMIT 1").fetchone()
                if raw is None:return None
                row=self._row(db,raw['id'])
                try:
                    parent,head,version=self._parent(db,row['upgrade_id'],row['deployment_id'],row['actor_hash'],row['session_hash'],write=True)
                    if not self._receipt(db,row,parent):
                        if self._state(db,parent,head,version,row['actor_hash'],row['session_hash'])!=row['expected_epoch'] or head['fingerprint']!=row['expected_head']:
                            raise InstallConflict('收尾维护身份已变化。')
                    else:return self._public(db,self._row(db,row['id']),parent)
                except (ValueError,PermissionError):
                    parent=q._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[row['upgrade_id']]).fetchone())
                    db.execute("UPDATE application_upgrade_cleanup SET status='rejected',error_code='admission_rejected' WHERE id=?",[row['id']])
                    return self._public(db,self._row(db,row['id']),parent)
                token=secrets.token_urlsafe(32)
                db.execute("UPDATE application_upgrade_cleanup SET status='running',epoch=epoch+1,token_hash=? WHERE id=?",[hashlib.sha256(token.encode()).hexdigest(),row['id']])
                row=self._row(db,row['id'])
            execution=PublishedCleanupExecution(self,row,token,permit)
            error_code='result_verification_required'
            try:
                execution.check();self.driver.execute(execution)
            except PermissionError:error_code='authorization_required'
            except CapacityError:error_code='capacity_verification_required'
            except ValueError:error_code='resource_verification_required'
            except Exception:pass # Only original durable receipts decide completion.
            with self.store._write() as db:
                current=self._row(db,row['id'])
                if (current['status']!='running' or current['epoch']!=row['epoch']
                        or not hmac.compare_digest(current['token_hash'] or '',hashlib.sha256(token.encode()).hexdigest())):
                    raise InstallConflict('原收尾执行权已变化，未改写其他请求。')
                parent=q._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[row['upgrade_id']]).fetchone())
                if not self._receipt(db,current,parent):
                    db.execute("UPDATE application_upgrade_cleanup SET status='needs_recovery',token_hash=NULL,error_code=? WHERE id=?",[error_code,row['id']])
                return self._public(db,self._row(db,row['id']),parent)


@dataclass
class PublishedCleanupExecution:
    requests:object
    row:dict
    token:str
    permit:object

    def check(self):
        r=self.requests;q=r.queue;self.permit.check(q.store)
        with r.store._write() as db:return self._current(db)

    def _current(self,db):
        r=self.requests;q=r.queue;self.permit.check(q.store)
        row=r._row(db,self.row['id'])
        if (row['status']!='running' or row['epoch']!=self.row['epoch']
                or not hmac.compare_digest(row['token_hash'] or '',hashlib.sha256(self.token.encode()).hexdigest())):
            raise InstallConflict('原收尾执行身份已失效。')
        parent,head,version=r._parent(db,row['upgrade_id'],row['deployment_id'],row['actor_hash'],row['session_hash'],write=True)
        if (head['fingerprint']!=row['expected_head'] or r._state(db,parent,head,version,row['actor_hash'],row['session_hash'])!=row['expected_epoch']):
            raise InstallConflict('原收尾版本或维护代次已变化。')
        return version


class PublishedUpgradeCleanupDriver:
    """Private assembly over the existing complete inspector/storage/closer."""
    def __init__(self,queue,inspector,storage):
        from .restored_upgrade_inspector import RestoredDeploymentInspector
        from .upgrade_storage import UpgradeBackupStorage
        if (not isinstance(inspector,RestoredDeploymentInspector) or not isinstance(storage,UpgradeBackupStorage)
                or inspector.coordinator is not queue.coordinator or storage.coordinator is not queue.coordinator):
            raise ValueError('发布收尾需要同一部署的完整资源及存储检查器。')
        self.queue,self.inspector,self.storage=queue,inspector,storage

    def execute(self,execution):
        from .restored_upgrade_inspector import RestoredResourceObservation
        from .upgrade_capacity import UpgradeCapacity
        if not isinstance(execution,PublishedCleanupExecution) or execution.requests.queue is not self.queue:
            raise ValueError('收尾执行器不属于此原发布队列。')
        version=execution.check();inspector=self.inspector
        from .published_business_quiescence import PublishedBusinessQuiescence
        quiescence=PublishedBusinessQuiescence(execution,inspector)
        quiescence.resume()
        from .published_business_discovery import PublishedBusinessDiscovery
        PublishedBusinessDiscovery(self.queue,inspector).confirm(execution)
        execution.check()
        context=current_deployment_components(inspector.resumes,inspector.catalog,version,permit=execution.permit)
        if context.version!=version:raise InstallConflict('当前资源解析返回了其他版本。')
        registry=self.storage.observe(context,permit=execution.permit)
        execution.check()
        def verify(current,*,stopped=False):
            if current!=version:raise InstallConflict('收尾期间当前版本已变化。')
            execution.check()
            inspect=inspector.inspect_stopped if stopped else inspector.inspect
            proof=inspect(current,permit=execution.permit)
            if (type(proof) is not RestoredResourceObservation or proof.components.version!=current
                    or proof.head_fingerprint!=execution.row['expected_head']):
                raise InstallConflict('完整现场检查没有绑定该原发布。')
            actual=(self.storage.inspect_published_cleanup(execution,proof.components) if stopped
                else self.storage.observe(proof.components,permit=execution.permit))
            if actual.roots!=registry.roots:raise InstallConflict('收尾核对期间原物理根发生变化。')
            execution.check()
            return {'head_fingerprint':proof.head_fingerprint,'container_id':current.container_id,
                'release_digest':current.release_digest,'native_epoch':current.pg_epoch,'resources_unchanged':True}
        from .published_business_steps import PublishedBusinessSteps,business_ready,restore_original_business
        with self.queue.store._write() as db:
            execution._current(db)
            parent=self.queue._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',
                [execution.row['upgrade_id']]).fetchone())
            ready=business_ready(self.queue,db,parent)
        if not ready:
            from .upgrade_catalog import parse_approval
            from .managed_application_upgrade import ManagedApplicationUpgrade
            from .secrets_store import DeploymentSecrets
            source,runtime=self.queue.catalog.driver(parse_approval(parent['approval_doc']))
            driver=ManagedApplicationUpgrade._service(context.service,source,runtime)
            saved=DeploymentSecrets(self.queue.store,self.queue.coordinator.key).get('application-upgrade-env:'+parent['id'])
            if not isinstance(saved,dict) or not isinstance(saved.get('migration'),dict):
                raise InstallConflict('原业务恢复缺少已核对的分离角色环境。')
            quiescence.run(lambda:restore_original_business(
                PublishedBusinessSteps(execution,driver,components=context),saved['migration'],
                verify=lambda:verify(version,stopped=True)))
        return UpgradeCapacity.finish_published(self.queue,execution.row['upgrade_id'],registry,permit=execution.permit,
            actor_digest=execution.row['actor_hash'],session_digest=execution.row['session_hash'],verify_current=verify)
