"""Explicit original-upgrade write recovery, separate from readonly inspection.

The original logical input/resources/backup and budget stay bound. A new actor,
request lease and monotonic maintenance epoch own any writes. Old workers never
regain authority. Database receipts recovered by inspection stay separate from
the original missing stdout. Public normal upgrade admission remains disabled.
"""
from dataclasses import dataclass
import hashlib
import hmac
import json
import sqlite3
import time

from .application_upgrades import UpgradeExecution,authenticated_upgrade_step
from .application_versions import ApplicationVersion
from .backup_requests import _encoded
from .capacity import CapacityError
from .current_deployment import retained_deployment_components as retained_restored_components
from .local_application import LocalApplication
from .managed_application_upgrade import ManagedApplicationUpgrade
from .secrets_store import DeploymentSecrets
from .state import InstallConflict
from .upgrade_backup import UpgradeBackupProducer
from .upgrade_job import UpgradeJob
from .upgrade_recovery import UpgradeRecoveryExecution,STEPS
from .upgrade_catalog import parse_approval
from .upgrade_resources import UpgradePhaseResources
from .restore_resume import RestoreResumeRequests


def _mac(q,purpose,value):return q._mac(b'upgrade-continuation-'+purpose+b'-v1\0',value)


def _verified(q,row,purpose):
    if row is None:raise InstallConflict('原续行审计不存在。')
    row=dict(row);doc=row['document']
    if (not isinstance(doc,str) or len(doc.encode())>65536 or not hmac.compare_digest(row['authentication'],
            _mac(q,purpose,{'document':doc}))):raise InstallConflict('原续行审计无法认证。')
    return json.loads(doc),row['authentication']


def _sealed(db,identity):
    raw=db.execute('SELECT sealed FROM deployment_secret WHERE label=?',['application-upgrade-env:'+identity]).fetchone()
    return hashlib.sha256(bytes(raw['sealed'])).hexdigest() if raw else None


def _steps(q,db,parent):
    names=[r[0] for r in db.execute('SELECT step FROM application_upgrade_step WHERE request_id=?',[parent['id']])]
    if any(name not in STEPS for name in names):raise InstallConflict('原任务有未知资源步骤。')
    return {name:authenticated_upgrade_step(q,db,parent,name) for name in names}


def _ledger(q,identity):
    ledger=q.coordinator.capacity
    if ledger is None:raise CapacityError('原任务缺少主机容量账本。')
    with ledger._write() as db:
        ledger._metadata(db)
        row=db.execute('SELECT * FROM capacity_claim WHERE operation_id=?',[identity]).fetchone()
        if row is None:raise CapacityError('原完整峰值预留丢失，未另建或释放。')
        return dict(row)


def _lineage(q,db,parent,actual):
    base=q._capacity_document(parent)
    if base is None:raise CapacityError('原任务没有认证的冻结预算。')
    base_auth=base.get('completion',{}).get('previous_authentication',parent['capacity_authentication'])
    if (actual['instance_id']!=parent['deployment_id'] or json.loads(actual['plan'])!=base['plan']
            or hashlib.sha256(actual['plan'].encode()).hexdigest()!=actual['fingerprint']):
        raise CapacityError('原主机预留的部署或计划已变化。')
    rows=db.execute('SELECT * FROM application_upgrade_capacity_handoff WHERE upgrade_id=?',[parent['id']]).fetchall()
    if len(rows)>64:raise CapacityError('原容量接管记录超出有界范围。')
    history=[]
    for raw in rows:
        value,auth=_verified(q,raw,b'capacity')
        creator=q._recoveries._authenticated(db.execute('SELECT * FROM application_upgrade_recovery WHERE id=?',[raw['recovery_id']]).fetchone())
        if (value['upgrade_id']!=parent['id'] or value['base_auth']!=base_auth
                or value['request_hash']!=creator['input_hash'] or creator['action']!='continue-original'
                or creator['upgrade_id']!=parent['id'] or value['to_epoch']!=value['from_epoch']+1
                or value['plan']!=base['plan']):raise CapacityError('原容量接管链与原预算或人员授权不符。')
        confirmed=raw['confirmation_auth']
        if confirmed is not None:
            if not hmac.compare_digest(confirmed,_mac(q,b'capacity-confirm',{'input':auth})):
                raise CapacityError('原容量接管完成记录无法认证。')
            if value['to_epoch']>actual['epoch']:raise CapacityError('主机账本落后于已确认的接管代次。')
        history.append(value)
    epoch,token=actual['epoch'],actual['token_hash'];seen=set()
    while epoch!=base['operation_epoch'] or token!=base['capacity_hash']:
        match=[v for v in history if v['to_epoch']==epoch and v['grant_hash']==token]
        if len(match)!=1 or epoch in seen:raise CapacityError('原容量当前执行者不属于认证接管链。')
        seen.add(epoch);epoch,token=match[0]['from_epoch'],match[0]['prior_grant_hash']
    return actual['epoch']


def effective_capacity_epoch(q,db,parent):
    return _lineage(q,db,parent,_ledger(q,parent['id']))


@dataclass
class ContinuedCapacity:
    session:object
    registry:object
    grant:object

    def check(self):
        self.session.check();self.session.requests.queue.coordinator.capacity.check(self.grant,self.registry)

    def complete(self):
        s=self.session;q=s.requests.queue
        def boundary():
            # The host ledger writer must never acquire the Root writer.
            # Recheck fresh actor/scope/business/root facts immediately before
            # its durable release, not only after that irreversible boundary.
            s.permit.check(q.store)
            db=sqlite3.connect(q.store.path.as_uri()+'?mode=ro',uri=True,timeout=3)
            db.row_factory=sqlite3.Row
            try:
                db.execute('PRAGMA query_only=ON');db.execute('BEGIN')
                parent,_=s.published(db)
                q._capacity_completion_ready(db,parent['id'],q._capacity_document(parent)['capacity_hash'],
                    s.row['actor_hash'],s.row['session_hash'])
                return parent
            finally:db.close()
        parent=boundary()
        q.coordinator.capacity.complete(self.grant,self.registry,check_current=boundary)
        q._capacity_complete(parent['id'],q._capacity_document(parent)['capacity_hash'],permit=s.permit,
            actor_digest=s.row['actor_hash'],session_digest=s.row['session_hash'],source='authorized-recovery')


class ContinuationSession(UpgradeRecoveryExecution):
    def __init__(self,execution,claim):
        super().__init__(execution.requests,execution.row,execution.token,execution.permit)
        self.claim=claim;self._inspection_binding=execution._inspection_binding
        self._business_inspection_binding=execution._business_inspection_binding

    def _current(self,db):
        q=self.requests.queue;self.permit.check(q.store);self.requests._authority(db,self.row,self.token)
        if self.row['action']!='continue-original' or self.row['expires_at']<=time.time():
            raise InstallConflict('原任务写入恢复授权已失效。')
        claim,_=_verified(q,db.execute('SELECT * FROM application_upgrade_continuation_claim WHERE recovery_id=?',[self.row['id']]).fetchone(),b'claim')
        if claim!=self.claim or claim['request_hash']!=self.row['input_hash']:
            raise InstallConflict('原写入接管合同变化。')
        parent=q._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[self.row['upgrade_id']]).fetchone())
        head=q._head(db,parent['deployment_id']);version=ApplicationVersion(**head['version'])
        q.authorize(db,version,self.row['actor_hash'],self.row['session_hash'],write=True)
        root=db.execute('SELECT state,phase,epoch,token_hash FROM maintenance_operation WHERE id=?',[claim['root_id']]).fetchone()
        if (parent!=claim['parent'] or head['fingerprint']!=self.row['expected_head']
                or root is None or tuple(root)!=('running','upgrade_continue',claim['root_epoch'],self.row['token_hash'])
                or _sealed(db,parent['id'])!=claim['sealed_hash']):raise InstallConflict('原任务、维护身份或私有环境变化。')
        actual=_steps(q,db,parent)
        if not set(claim['steps'])<=set(actual):raise InstallConflict('原资源步骤丢失。')
        for name,value in actual.items():
            if value==claim['steps'].get(name):continue
            owned,_=_verified(q,db.execute('SELECT * FROM application_upgrade_continuation_write WHERE recovery_id=? AND step=?',
                [self.row['id'],name]).fetchone(),b'write')
            if owned!={'request_hash':self.row['input_hash'],'step':name,'record':value}:
                raise InstallConflict('原资源变化不是当前写入恢复产生的记录。')
        self.original=version
        self.approval=parse_approval(parent['approval_doc'])
        return parent

    def audit(self,db,name):
        q=self.requests.queue;self.requests._authority(db,self.row,self.token)
        parent=q._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[self.row['upgrade_id']]).fetchone())
        value={'request_hash':self.row['input_hash'],'step':name,'record':authenticated_upgrade_step(q,db,parent,name)}
        doc=_encoded(value).decode()
        db.execute('INSERT OR REPLACE INTO application_upgrade_continuation_write VALUES(?,?,?,?)',
            [self.row['id'],name,doc,_mac(q,b'write',{'document':doc})])

    def published(self,db):
        q=self.requests.queue;self.permit.check(q.store);self.requests._authority(db,self.row,self.token)
        parent=q._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[self.row['upgrade_id']]).fetchone())
        head=q._head(db,parent['deployment_id']);version=ApplicationVersion(**head['version'])
        q.authorize(db,version,self.row['actor_hash'],self.row['session_hash'],write=True)
        if (parent['status']!='succeeded' or version.generation_id!=parent['id']
                or version.root_epoch!=self.claim['root_epoch'] or q._public(parent)['result']['head_fingerprint']!=head['fingerprint']):
            raise InstallConflict('当前版本不是此次原任务恢复的实际发布结果。')
        return parent,head

    def admit(self,registry):
        q=self.requests.queue;parent=self.check();base=q._capacity_document(parent)
        if base is None or base['state']!='held' or q.coordinator.capacity._plan(registry,base['budget'])!=base['plan']:
            raise CapacityError('原冻结峰值或物理存储合同不同。')
        actual=_ledger(q,parent['id'])
        if actual['state']!='active' or actual['cursor']!=0:
            raise CapacityError('原任务的完整峰值已不处于可接管状态。')
        with q.store._write() as db:
            self._current(db);epoch=_lineage(q,db,parent,actual)
            claim_auth=db.execute('SELECT authentication FROM application_upgrade_continuation_claim WHERE recovery_id=?',[self.row['id']]).fetchone()[0]
            token=_mac(q,b'capacity-token',{'request_hash':self.row['input_hash'],'claim':claim_auth,
                'base':parent['capacity_authentication'],'epoch':epoch+1})
            value={'upgrade_id':parent['id'],'request_hash':self.row['input_hash'],'base_auth':parent['capacity_authentication'],
                'from_epoch':epoch,'to_epoch':epoch+1,'prior_grant_hash':actual['token_hash'],
                'grant_hash':hashlib.sha256(token.encode()).hexdigest(),'plan':base['plan']}
            doc=_encoded(value).decode();auth=_mac(q,b'capacity',{'document':doc})
            db.execute('INSERT INTO application_upgrade_capacity_handoff(recovery_id,upgrade_id,document,authentication) VALUES(?,?,?,?)',
                [self.row['id'],parent['id'],doc,auth])
        grant=q.coordinator.capacity.reserve(registry,parent['id'],epoch+1,token,base['budget'])
        self.check();q.coordinator.capacity.check(grant,registry)
        with q.store._write() as db:
            self._current(db)
            db.execute('UPDATE application_upgrade_capacity_handoff SET confirmation_auth=? WHERE recovery_id=?',
                [_mac(q,b'capacity-confirm',{'input':auth}),self.row['id']])
        return ContinuedCapacity(self,registry,grant)

    def starting(self,step,identity):
        q=self.requests.queue
        with q.store._write() as db:
            self._current(db)
            previous=[]
            for row in db.execute('SELECT * FROM application_upgrade_continuation_start WHERE upgrade_id=? AND step=?',[self.row['upgrade_id'],step]):
                value,auth=_verified(q,row,b'start')
                creator=self.requests._authenticated(db.execute('SELECT * FROM application_upgrade_recovery WHERE id=?',[row['recovery_id']]).fetchone())
                if (value['container_id']!=identity or value['step']!=step or value['upgrade_id']!=self.row['upgrade_id']
                        or value['request_hash']!=creator['input_hash'] or creator['upgrade_id']!=self.row['upgrade_id']
                        or creator['action']!='continue-original' or creator['token_hash'] is not None):
                    raise InstallConflict('原启动意图的CID、动作或失效执行者不符。')
                previous.append(auth)
            value={'request_hash':self.row['input_hash'],'upgrade_id':self.row['upgrade_id'],
                'container_id':identity,'step':step,'previous_attempts':sorted(previous)}
            doc=_encoded(value).decode()
            db.execute('INSERT INTO application_upgrade_continuation_start VALUES(?,?,?,?,?)',
                [self.row['id'],self.row['upgrade_id'],step,doc,_mac(q,b'start',{'document':doc})])


class ContinuedUpgradeExecution(UpgradeExecution):
    def __init__(self,session):
        self.session=session;parent=session.check()
        super().__init__(session.requests.queue,parent,session.token,session.permit)
        self.original=session.original

    def _current(self,db):
        parent=self.session._current(db);self.original=self.session.original
        return parent

    def _record_writer(self,db,step):self.session.audit(db,step)

    def publication_epoch(self,current):return self.session.claim['root_epoch']

    @property
    def _native_binding(self):return self.session._inspection_binding

    def native_proof(self):
        engine,context,registry=self.session._inspection_binding
        return engine.read(self.session,context,registry,self.session.row['id'])

    def inspection_resources(self):return self.session.inspection_resources()

    def _step(self,db,name):
        row=super()._step(db,name)
        if (name in ('business_close','business_pause') and row is not None and row['result'] is None
                and self.session._business_inspection_binding is not None):
            from .upgrade_business_inspection import recorded_business_observation
            observed=recorded_business_observation(self.queue,db,self.session._current(db),name)
            if observed is not None:
                row={**row,'recovered_result':observed.maintenance,'business_inspection_id':observed.inspection_id}
        if name=='database' and row is not None and row['result'] is None and self._native_binding is not None:
            # Root SQL is already open here; the caller must not invoke the
            # physical probe reader recursively. Use the prevalidated receipt
            # cached by refresh_native(), revalidated outside each transaction.
            proof=self.proof
            if proof is not None and proof.outcome=='committed':
                row={**row,'result':proof.transition_receipt,'recovered_result':proof.transition_receipt,
                    'recovered_outcome':'committed','recovery_inspection_id':proof.inspection_id}
        return row

    def _step_complete(self,name,row):
        return super()._step_complete(name,row) or (name in ('business_close','business_pause') and row is not None
            and row.get('business_inspection_id') is not None and row.get('recovered_result') is not None)

    def refresh_native(self):self.proof=self.native_proof() if self._native_binding is not None else None


class UpgradeContinuation:
    def __init__(self,queue,resumes,producer):
        if (not isinstance(resumes,RestoreResumeRequests) or not isinstance(producer,UpgradeBackupProducer)
                or resumes.restores.coordinator is not queue.coordinator or producer.capacity.coordinator is not queue.coordinator
                or producer.storage is None):raise ValueError('原任务续行需要同一私有部署和冻结容量准备器。')
        self.queue,self.resumes,self.producer=queue,resumes,producer
        with queue.store._write() as db:
            db.execute('CREATE TABLE IF NOT EXISTS application_upgrade_continuation_claim(recovery_id TEXT PRIMARY KEY,document TEXT NOT NULL,authentication TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS application_upgrade_continuation_write(recovery_id TEXT NOT NULL,step TEXT NOT NULL,document TEXT NOT NULL,authentication TEXT NOT NULL,PRIMARY KEY(recovery_id,step))')
            db.execute('CREATE TABLE IF NOT EXISTS application_upgrade_capacity_handoff(recovery_id TEXT PRIMARY KEY,upgrade_id TEXT NOT NULL,document TEXT NOT NULL,authentication TEXT NOT NULL,confirmation_auth TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS application_upgrade_continuation_start(recovery_id TEXT NOT NULL,upgrade_id TEXT NOT NULL,step TEXT NOT NULL,document TEXT NOT NULL,authentication TEXT NOT NULL,PRIMARY KEY(recovery_id,step))')

    def abort(self,db,row):
        q=self.queue
        raw=db.execute('SELECT * FROM application_upgrade_continuation_claim WHERE recovery_id=?',[row['id']]).fetchone()
        if raw is None:return
        claim,_=_verified(q,raw,b'claim')
        if claim['request_hash']!=row['input_hash']:raise InstallConflict('原写入恢复归属不符。')
        db.execute("""UPDATE maintenance_operation SET state='needs_recovery',phase='upgrade_inspect_required',token_hash=NULL,updated_at=?
            WHERE id=? AND state='running' AND phase='upgrade_continue' AND epoch=? AND token_hash=?""",
            [time.time(),claim['root_id'],claim['root_epoch'],row['token_hash']])

    def claim(self,execution):
        q=self.queue
        with q.store._write() as db:
            parent=execution._current(db)
            if execution.row['action']!='continue-original':raise InstallConflict('只读核对不授予原任务写入权限。')
            root_id=execution.original.restore_id or parent['id']
            root=dict(db.execute('SELECT * FROM maintenance_operation WHERE id=?',[root_id]).fetchone())
            value={'request_hash':execution.row['input_hash'],'root_id':root_id,'root_epoch':root['epoch']+1,
                'parent':parent,'steps':_steps(q,db,parent),'sealed_hash':_sealed(db,parent['id'])}
            doc=_encoded(value).decode()
            if len(doc.encode())>65536:raise InstallConflict('原写入恢复快照超出有界范围。')
            db.execute('INSERT INTO application_upgrade_continuation_claim VALUES(?,?,?)',
                [execution.row['id'],doc,_mac(q,b'claim',{'document':doc})])
            db.execute("UPDATE maintenance_operation SET state='running',phase='upgrade_continue',epoch=?,token_hash=?,updated_at=? WHERE id=?",
                [value['root_epoch'],execution.row['token_hash'],time.time(),root_id])
        return ContinuationSession(execution,value)

    def execute(self,execution,decision):
        if execution.row['action']!='continue-original' or decision.resources_verified is not True:
            raise InstallConflict('原任务缺少独立写入授权或完整物理核对。')
        q=self.queue;parent=execution.check()
        extra={}
        if execution.original.restore_id is None:
            steps=[execution.step(name) for name in STEPS]
            extra={'extra_container_ids':tuple(sorted({row['container_id'] for row in steps
                if row is not None and row['container_id'] is not None}|
                {row.container_id for row in execution.inspection_resources()}|
                ({decision.observation.application_id} if getattr(execution,'_discovered_application',None) else set())))}
        context=retained_restored_components(self.resumes,q.catalog,execution.original,permit=execution.permit,**extra)
        registry=self.producer.storage.inspect_retained(execution,context)
        saved=DeploymentSecrets(q.store,q.coordinator.key).get('application-upgrade-env:'+parent['id'])
        target_release,target_runtime=q.catalog.target(execution.approval)
        driver_release,driver_runtime=q.catalog.driver(execution.approval)
        target=ManagedApplicationUpgrade._service(context.service,target_release,target_runtime,generation=parent['id'])
        driver=ManagedApplicationUpgrade._service(context.service,driver_release,driver_runtime)
        q.catalog.revalidate(execution.approval)
        target._validate_image();driver._validate_image();target._validate_network()
        if decision.stage=='before_native':
            job=UpgradeJob(driver,execution.transition);job.environment=dict(saved['migration'])
            if job.inspected(allow_created=True)['State']['Status']!='created':
                raise InstallConflict('原已退出未提交任务需要独立重试代次，不能重启原CID。')
        session=self.claim(execution);hold=session.admit(registry);e=ContinuedUpgradeExecution(session)
        # Inspection never writes the original worker's missing receipt. Under
        # this distinct continuation authority, re-observe the stopped process
        # and record completion with the existing authenticated writer audit.
        # The claim keeps the original null result and the new actor identity.
        with q.store._write() as db:
            stopped=e._step(db,'old_application')
        if stopped is not None and stopped['result'] is None:
            if (decision.stage!='quiescent' or stopped['contract']!={
                    'container_id':e.original.container_id,'image_id':context.service.image}):
                raise InstallConflict('缺失停止回执不属于已验证的原停写阶段。')
            e.check();hold.check()
            value=LocalApplication(context.service).observe_stop(
                context.environments['runtime'],e.original.container_id)
            e.check();hold.check()
            e.stopped(value)
        with q.store._write() as db:
            application=e._step(db,'new_application')
        if application is not None and application['container_id'] is None:
            identity=decision.observation.application_id
            expected={'name':target.name,'image_id':target.image,'release_digest':target_release.digest,
                'generation_id':parent['id'],'environment_hash':q._mac(
                    b'application-upgrade-environment-v1\0',{'environment':saved['runtime']})}
            if (decision.stage not in ('before_start','after_start') or identity is None
                    or identity!=getattr(execution,'_discovered_application',None)
                    or application['contract']!=expected):
                raise InstallConflict('原空应用观察缺少同一候选、批准意图和完整阶段核对。')
            e.check();hold.check()
            actual=LocalApplication(target).inspect(saved['runtime'],allow_created=True)
            state='created' if decision.stage=='before_start' else 'running'
            if actual is None or actual['Id']!=identity or actual['State']['Status']!=state:
                raise InstallConflict('已发现原应用在新授权登记前发生变化。')
            e.check();hold.check()
            e.observe('new_application',identity)
        e.refresh_native();observer=UpgradePhaseResources(e,self.resumes,context,self.producer,registry)
        phase=decision.stage
        def current():e.check();hold.check()
        def verify(stage):
            current();e.refresh_native()
            with q.store._write() as db:
                native=e._step(db,'database');app=e._step(db,'new_application')
            after=stage in ('after_native','before_start','after_start')
            args={'release_digest':target_release.digest if after else e.original.release_digest,
                'pg_epoch':e.transition.to_epoch if after else e.original.pg_epoch}
            if stage=='before_stop':args['application_id']=e.original.container_id
            if native:args['job_id']=native['container_id']
            if app:args['application_id']=app['container_id']
            observer.verify(stage,**args)
        from .upgrade_steps import advance
        health=advance(e,old=context.service,target=target,driver=driver,
            environments={**saved,'old_runtime':context.environments['runtime']},phase=phase,
            verify=verify,current=current,application_factory=LocalApplication,job_factory=UpgradeJob,
            starting=session.starting)
        e.publish(health)
        from .published_business_steps import business_ready
        with q.store._write() as db:
            parent,_=session.published(db)
            ready=business_ready(q,db,parent)
        # Publication deliberately keeps admission closed. Reopening original
        # switches belongs to a distinct restore_business/cleanup authority.
        # Finishing this continuation must not falsely finish that maintenance.
        if ready:hold.complete()
        with q.store._write() as db:
            parent,head=session.published(db)
            result={'stage':'complete' if ready else 'published','resources_verified':True,
                'reason':'original_continued' if ready else 'original_published_business_pending','original_id':parent['id'],
                'deployment_id':parent['deployment_id'],'head_fingerprint':head['fingerprint'],'maintenance_epoch':session.claim['root_epoch'],
                'next_action':'none' if ready else 'restore-business'}
            doc=_encoded(result).decode()
            digest=q._mac(b'application-upgrade-recovery-result-v1\0',{'input_hash':execution.row['input_hash'],'result_doc':doc})
            db.execute("UPDATE application_upgrade_recovery SET status='succeeded',token_hash=NULL,error_code='',result_doc=?,result_hash=?,updated_at=? WHERE id=?",
                [doc,digest,time.time(),execution.row['id']])
        return execution.requests.get(execution.row['id'],actor_digest=execution.row['actor_hash'],session_digest=execution.row['session_hash'])
