"""End prepared, unswitched work without inventing an application version.

This is a private Root worker primitive. It never deletes resources, replays a
child, restores a backup or changes business switches. Unknown/closed business
state remains recovery work. Both original failure and retained material are
authenticated in the closure receipt; host capacity completion is retryable.
"""
from dataclasses import dataclass
import hashlib
import hmac
import json
import sqlite3
import time
import uuid

from .application_versions import ApplicationVersion
from .backup_requests import BackupRequests,_encoded,_identity
from .state import InstallConflict
from .upgrade_guard import DeploymentGuard


@dataclass(frozen=True)
class PreparedAbortObservation:
    registry:object
    phase:object


class PreparedAbortEvidence:
    """Readonly original facade carrying the fresh abort worker's authority."""
    def __init__(self,owner,state,permit,check_current):
        from .upgrade_catalog import parse_approval
        self.queue=owner.queue;self.row=state['parent'];self.original=ApplicationVersion(**state['head']['version'])
        self.approval=parse_approval(self.row['approval_doc']);self.permit=permit
        self._check=check_current;self._state=state

    def check(self):
        self.permit.check(self.queue.store)
        if self._check()!=self._state:raise InstallConflict('原准备现场在核对期间变化。')
        return self.row

    def _step(self,db,name):
        from .application_upgrades import authenticated_upgrade_step
        return authenticated_upgrade_step(self.queue,db,self.row,name)

    @property
    def transition(self):
        from .upgrade_contract import ReleaseTransition
        self.check();v=self.original;a=self.approval;r=self.row
        return ReleaseTransition(r['id'],v.installation_id,v.business_instance_id,a.from_release,a.to_release,
            v.pg_epoch,v.pg_epoch+1,a.schema_hash,r['input_hash'],r['mode'],r['reverts'])


class PreparedAbortInspector:
    def __init__(self,queue,resumes,producer):
        from .upgrade_reconciliation import RestoredUpgradeRecoveryInspector
        # Reuse the existing composition checks, without submitting a recovery.
        RestoredUpgradeRecoveryInspector(queue,resumes,producer)
        self.queue,self.resumes,self.producer=queue,resumes,producer

    def observe(self,evidence):
        from .current_deployment import retained_deployment_components
        from .upgrade_resources import UpgradePhaseResources
        if not isinstance(evidence,PreparedAbortEvidence) or evidence.queue is not self.queue:
            raise ValueError('准备收尾需要同一原任务及新授权。')
        evidence.check();v=evidence.original
        with self.queue.store._write() as db:
            steps=[evidence._step(db,r[0]) for r in db.execute(
                'SELECT step FROM application_upgrade_step WHERE request_id=?',[evidence.row['id']])]
        extra={} if v.restore_id else {'extra_container_ids':tuple(sorted(s['container_id'] for s in steps))}
        context=retained_deployment_components(self.resumes,self.queue.catalog,v,permit=evidence.permit,**extra)
        registry=self.producer.storage._observe(context,permit=evidence.permit)
        phase=UpgradePhaseResources(evidence,self.resumes,context,self.producer,registry).verify_prepared_abort()
        evidence.check()
        return PreparedAbortObservation(registry,phase)


class PreparedUpgradeAbort:
    def __init__(self,queue,inspector):
        from .application_upgrades import ApplicationUpgradeRequests
        if (not isinstance(queue,ApplicationUpgradeRequests) or not isinstance(inspector,PreparedAbortInspector)
                or inspector.queue is not queue):raise ValueError('准备收尾需要真实原队列和固定现场检查器。')
        self.queue,self.store,self.inspector=queue,queue.store,inspector
        with self.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS application_upgrade_prepared_abort(
                id TEXT PRIMARY KEY,key_hash TEXT NOT NULL UNIQUE,upgrade_id TEXT NOT NULL UNIQUE,
                document TEXT NOT NULL,authentication TEXT NOT NULL)''')

    def _mac(self,value):return self.queue._mac(b'application-upgrade-prepared-abort-v1\0',value)

    def _state(self,db,identity,epoch,actor,session):
        from .application_upgrades import authenticated_upgrade_step
        q=self.queue
        parent=q._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[identity]).fetchone())
        head=q._head(db,parent['deployment_id']);v=ApplicationVersion(**head['version'])
        q.authorize(db,v,actor,session,write=True)
        if q.authority is not None:
            for action,target in (('inspect',parent['target_release']),('cleanup',v.release_digest)):
                q.authority.require_intent(db,v,actor,session,action=action,target_release=target,original_id=identity)
        root=db.execute('SELECT kind,state,phase,epoch,token_hash FROM maintenance_operation WHERE id=?',
            [v.restore_id or identity]).fetchone()
        capacity=q._capacity_document(parent)
        if (parent['status']!='needs_recovery' or parent['epoch']!=epoch or parent['token_hash'] is not None
                or parent['root_epoch'] is None or parent['guard_doc'] is None or head['fingerprint']!=parent['expected_head']
                or root is None or tuple(root)[:3]!=('restore' if v.restore_id else 'upgrade','needs_recovery','upgrade_inspect_required')
                or root['token_hash'] is not None or root['epoch']<parent['root_epoch']
                or capacity is None or capacity['state']!='held'):
            raise InstallConflict('原任务、当前版本或准备维护边界变化，未收尾。')
        names={r[0] for r in db.execute('SELECT step FROM application_upgrade_step WHERE request_id=?',[identity])}
        if names not in ({'backup'},{'backup','business_close'}):
            raise InstallConflict('原任务已停止、转换或存在未知步骤，不能按未切换准备收尾。')
        steps={name:authenticated_upgrade_step(q,db,parent,name) for name in sorted(names)}
        if (steps['backup']['container_id'] is None or steps['backup']['result'] is None
                or any(s['container_id'] is None for s in steps.values())
                or 'business_close' in steps and steps['business_close']['result'] is not None):
            raise InstallConflict('原备份未完成或业务关闭结果需要独立恢复。')
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if ('upgrade_compensation_grant' in tables and db.execute(
                "SELECT 1 FROM upgrade_compensation_grant WHERE original_id=? AND status IN ('queued','running','needs_recovery')",
                [identity]).fetchone()):raise InstallConflict('原升级存在未结束补偿授权。')
        for table in ('application_upgrade_recovery','application_upgrade_compensation','application_upgrade_native_inspection'):
            if table not in tables:continue
            columns={r[1] for r in db.execute('PRAGMA table_info('+table+')')}
            if {'upgrade_id','status'}<=columns and db.execute('SELECT 1 FROM '+table+
                    " WHERE upgrade_id=? AND status IN ('queued','running','needs_recovery')",[identity]).fetchone():
                raise InstallConflict('原任务仍有未结束的恢复执行，不能竞争收尾。')
        secret=db.execute('SELECT hex(sealed) FROM deployment_secret WHERE label=?',
            ['application-upgrade-env:'+identity]).fetchone()
        if secret is None:raise InstallConflict('原准备缺少私有环境，不能核对。')
        return {'parent':parent,'head':head,'root':dict(root),'steps':steps,'sealed':secret[0]}

    def finish(self,request_key,upgrade_id,*,expected_epoch,actor_digest,session_digest,confirmation):
        if confirmation!='ABORT PREPARED UPGRADE' or type(expected_epoch) is not int or expected_epoch<1:
            raise ValueError('必须明确确认未切换准备收尾和原任务代次。')
        BackupRequests._bindings(actor_digest,session_digest)
        q=self.queue;identity=_identity(upgrade_id);key=BackupRequests._key(request_key)
        bindings={'key_hash':key,'upgrade_id':identity,'expected_epoch':expected_epoch,
            'actor_hash':actor_digest,'session_hash':session_digest}
        with q.coordinator.exclusive_operation() as permit:
            def current():
                permit.check(self.store)
                with self.store._write() as db:return self._state(db,identity,expected_epoch,actor_digest,session_digest)
            with self.store._write() as db:
                previous=db.execute('SELECT * FROM application_upgrade_prepared_abort WHERE key_hash=?',[key]).fetchone()
                if previous is not None:
                    doc=json.loads(previous['document'])
                    if (not hmac.compare_digest(previous['authentication'],self._mac(doc))
                            or any(doc.get(k)!=v for k,v in bindings.items())):raise InstallConflict('原收尾key已绑定其他身份。')
                    head=q._head(db,doc['deployment_id'])
                    q.authorize(db,ApplicationVersion(**head['version']),actor_digest,session_digest,write=False)
                    read_prepared_abort(q,db,identity)
                    return doc['result']
            before=current();e=PreparedAbortEvidence(self,before,permit,current)
            observed=self.inspector.observe(e)
            from .upgrade_resources import UpgradePhaseObservation
            from .storage import StorageRegistry
            from .application_versions import _digest
            v=e.original;p=observed.phase if isinstance(observed,PreparedAbortObservation) else None
            if (not isinstance(p,UpgradePhaseObservation) or p.phase!='before_stop'
                    or p.head_fingerprint!=before['head']['fingerprint'] or p.old_application_id!=v.container_id
                    or not _digest(p.database_id) or p.database_id==v.container_id or p.native_epoch!=v.pg_epoch
                    or not isinstance(observed.registry,StorageRegistry) or observed.registry.target_instance!=v.deployment_id
                    or p.resources<2+len(before['steps'])):
                raise InstallConflict('原准备资源与业务未关闭事实缺少可信完整证明。')
            if current()!=before:raise InstallConflict('物理核对期间原任务变化。')
            document=q._capacity_document(before['parent']);ledger=q.coordinator.capacity
            if ledger is None or ledger._plan(observed.registry,document['budget'])!=document['plan']:
                raise InstallConflict('原主机容量根或预算不同。')
            # The Root writer is not held across the host-ledger transaction.
            # Read authority again inside the ledger's commit boundary, using
            # a query-only Root reader so opposite-order UI writers cannot
            # form a Root-writer/host-writer lock cycle.
            if current()!=before:raise InstallConflict('原收尾授权变化。')
            def release_current():
                permit.check(self.store)
                db=sqlite3.connect(self.store.path.as_uri()+'?mode=ro',uri=True,timeout=3)
                try:
                    db.row_factory=sqlite3.Row;db.execute('PRAGMA query_only=ON');db.execute('BEGIN')
                    if self._state(db,identity,expected_epoch,actor_digest,session_digest)!=before:
                        raise InstallConflict('容量释放边界的原收尾授权或现场变化。')
                finally:db.close()
            ledger.complete_verified(observed.registry,identity,document['operation_epoch'],document['budget'],
                check_current=release_current)
            with self.store._write() as db:
                if self._state(db,identity,expected_epoch,actor_digest,session_digest)!=before:
                    raise InstallConflict('容量收尾后原授权或任务变化，尚未结束原维护。')
                parent=before['parent'];root=before['root'];epoch=root['epoch']+1
                guard=DeploymentGuard(before['head']['fingerprint'],v.restore_id,epoch)
                result={'id':identity,'status':'aborted','head_fingerprint':before['head']['fingerprint'],
                    'guard':json.loads(guard.document())}
                receipt={**bindings,'deployment_id':v.deployment_id,'from_guard':json.loads(parent['guard_doc']),
                    'root_from_epoch':root['epoch'],'failure':{k:parent[k] for k in ('status','phase','epoch','error_code')},
                    'snapshot_hash':hashlib.sha256(_encoded(before)).hexdigest(),'original':before,
                    'created_at':time.time(),'result':result}
                body=_encoded(result).decode()
                db.execute("UPDATE application_upgrade_request SET status='aborted',phase='prepared_aborted',epoch=epoch+1,result_doc=?,result_hash=?,updated_at=? WHERE id=?",
                    [body,q._mac(b'application-upgrade-result-v1\0',{'input_hash':parent['input_hash'],'result_doc':body}),time.time(),identity])
                db.execute('UPDATE maintenance_operation SET state=?,phase=?,epoch=?,token_hash=NULL,updated_at=? WHERE id=?',
                    ['awaiting_cutover' if v.restore_id else 'succeeded','local_ready' if v.restore_id else 'complete',epoch,time.time(),v.restore_id or identity])
                db.execute('INSERT INTO application_upgrade_prepared_abort VALUES(?,?,?,?,?)',
                    [str(uuid.uuid4()),key,identity,_encoded(receipt).decode(),self._mac(receipt)])
            return result


def read_prepared_abort(queue,db,identity):
    """Authenticate retained failure, immutable inputs and exact child records."""
    from .application_upgrades import authenticated_upgrade_step
    parent=queue._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[identity]).fetchone())
    raw=db.execute('SELECT * FROM application_upgrade_prepared_abort WHERE upgrade_id=?',[identity]).fetchone()
    if raw is None:raise InstallConflict('原准备收尾缺少认证审计。')
    doc=json.loads(raw['document'])
    if not hmac.compare_digest(raw['authentication'],queue._mac(b'application-upgrade-prepared-abort-v1\0',doc)):
        raise InstallConflict('原准备收尾审计无法认证。')
    original=doc['original'];before=original['parent'];result=queue._public(parent)['result']
    changed={'status','phase','epoch','result_doc','result_hash','updated_at'}
    if (parent['status']!='aborted' or parent['phase']!='prepared_aborted' or parent['epoch']!=before['epoch']+1
            or any(parent[k]!=v for k,v in before.items() if k not in changed)
            or result!=doc['result'] or doc['upgrade_id']!=identity
            or hashlib.sha256(_encoded(original)).hexdigest()!=doc['snapshot_hash']):
        raise InstallConflict('原准备收尾改变了原失败或不可变合同。')
    names={r[0] for r in db.execute('SELECT step FROM application_upgrade_step WHERE request_id=?',[identity])}
    if names!=set(original['steps']) or any(authenticated_upgrade_step(queue,db,parent,n)!=original['steps'][n] for n in names):
        raise InstallConflict('原准备收尾的保留子任务记录变化。')
    secret=db.execute('SELECT hex(sealed) FROM deployment_secret WHERE label=?',['application-upgrade-env:'+identity]).fetchone()
    if secret is None or secret[0]!=original['sealed']:raise InstallConflict('原准备收尾的私有环境变化。')
    return doc
