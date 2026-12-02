"""Original switch restoration evidence under fresh publication authority.

Uses the existing published-cleanup request and original authenticated step
journal. A new attempt never rewrites an earlier failed child or revives its
worker. No Docker IO is executed while holding the Root journal transaction.
"""
import hashlib
import hmac
import json
import uuid

from .application_upgrades import authenticated_upgrade_step
from .backup_requests import _encoded
from .business_maintenance import parse_business_state
from .business_maintenance_job import BusinessMaintenanceJob
from .docker_service import DockerService
from .state import InstallConflict
from .upgrade_catalog import parse_approval
from .application_versions import _digest
from .release import CHANNEL_SWITCH_MAINTENANCE_CAPABILITY


def business_step(name):
    if not isinstance(name,str):return None
    for action in ('restore','inspect'):
        prefix='business_'+action+'_'
        if name.startswith(prefix):
            identity=name[len(prefix):]
            try:
                if str(uuid.UUID(identity))==identity:return action,identity
            except (ValueError,TypeError,AttributeError):pass
    return None


def transition_for(queue,db,parent):
    history,transitions=queue.versions._history(db,parent['deployment_id'])
    t=transitions.get(parent['id'])
    if t is None or t.contract_hash!=parent['input_hash']:
        raise InstallConflict('原发布没有相同输入的实际版本转换。')
    return t


def published_business_records(queue,db,parent):
    names=[r[0] for r in db.execute("SELECT step FROM application_upgrade_step WHERE request_id=? AND (step LIKE 'business_restore_%' OR step LIKE 'business_inspect_%') ORDER BY step",[parent['id']])]
    if len(names)>128:raise InstallConflict('原业务恢复尝试过多，需要有界维护。')
    if not names:return {}
    history,_=queue.versions._history(db,parent['deployment_id'])
    heads=[entry['fingerprint'] for entry in history if entry['version']['generation_id']==parent['id']]
    if len(heads)!=1:raise InstallConflict('原业务恢复缺少唯一发布代次。')
    transition=transition_for(queue,db,parent);approval=parse_approval(parent['approval_doc'])
    image=approval.to_image if approval.mode=='upgrade' else approval.from_image
    result={}
    for name in names:
        parsed=business_step(name)
        if parsed is None:raise InstallConflict('原业务恢复步骤身份无效。')
        action,writer=parsed;row=authenticated_upgrade_step(queue,db,parent,name)
        raw=db.execute('SELECT document,authentication FROM application_upgrade_published_write WHERE writer_id=? AND step=?',[writer,name]).fetchone()
        if raw is None or not hmac.compare_digest(raw['authentication'],queue._mac(
                b'application-upgrade-published-write-v1\0',{'document':raw['document']})):
            raise InstallConflict('原业务恢复缺少当前写入者审计。')
        value=json.loads(raw['document'])
        if (set(value)!={'writer_id','writer_hash','actor_hash','session_hash','head','record'}
                or value['writer_id']!=writer
                or value['head']!=heads[0]
                or not all(_digest(value[k]) for k in ('writer_hash','actor_hash','session_hash','head'))):
            raise InstallConflict('原业务恢复审计与当前步骤不同。')
        if value['record']!=row:
            from .published_business_discovery import discovery_record
            discovery_record(queue,db,parent,name,value['record'],row)
        suffix=':'+writer if action=='inspect' else ':attempt:'+writer
        expected={'name':'siteos-cv-job-'+hashlib.sha256((transition.request_id+':business_'+action+suffix).encode()).hexdigest()[:24],
            'image_id':image,'action':action,'execution_id':writer,
            'transition_hash':hashlib.sha256(transition.document()).hexdigest()}
        if row['contract']!=expected or row['result'] is not None and row['container_id'] is None:
            raise InstallConflict('原业务恢复未绑定固定子任务合同和CID。')
        result[name]=row
    return result


def original_business_states(queue,db,parent,*,transition=None):
    """Original command receipts or separately authenticated closed observations.

    The latter never become a fabricated pause receipt. Its physical closed /
    quiescent postcondition is verified by the continuation and retained census.
    """
    t=transition_for(queue,db,parent) if transition is None else transition
    if t.request_id!=parent['id'] or t.contract_hash!=parent['input_hash']:
        raise InstallConflict('原业务快照不属于该认证升级转换。')
    states={}
    for action in ('close','pause'):
        name='business_'+action;row=authenticated_upgrade_step(queue,db,parent,name)
        if row is None:raise InstallConflict('原业务关闭/排空意图不完整。')
        value=row['result']
        if value is None:
            from .upgrade_business_inspection import recorded_business_observation
            observed=recorded_business_observation(queue,db,parent,name)
            if observed is None:raise InstallConflict('原业务关闭/排空凭据不完整。')
            value=parse_business_state(t,observed.maintenance,action='inspect')
            if value['state']!='closed':raise InstallConflict('原业务观察未证明关闭。')
        else:value=parse_business_state(t,value,action=action)
        if (value['release_digest'],value['epoch'])!=(t.from_release,t.from_epoch):
            raise InstallConflict('原业务关闭/排空不是来源native版本。')
        states[action]=value
    if any(states['close'][k]!=states['pause'][k] for k in ('snapshot_hash','accounts')):
        raise InstallConflict('原排空与关闭不是同一快照。')
    return states


def business_ready(queue,db,parent):
    closed=authenticated_upgrade_step(queue,db,parent,'business_close')
    if closed is None:
        driver=queue.catalog.driver(parse_approval(parent['approval_doc']))[0]
        if CHANNEL_SWITCH_MAINTENANCE_CAPABILITY in driver.capabilities:
            raise InstallConflict('签名业务维护路径缺少原关闭凭据，不能当作旧版升级。')
        return True
    t=transition_for(queue,db,parent)
    snapshot=original_business_states(queue,db,parent)['close']
    ready=False
    for name,row in published_business_records(queue,db,parent).items():
        if row['result'] is None:continue
        action,_=business_step(name)
        value=parse_business_state(t,row['result'],action=action)
        if (value['release_digest'],value['epoch'])!=(t.to_release,t.to_epoch):
            raise InstallConflict('原业务恢复没有绑定已发布版本。')
        if any(value[k]!=snapshot[k] for k in ('snapshot_hash','accounts')):
            raise InstallConflict('原业务恢复替换了渠道快照。')
        ready=ready or value['state']=='restored'
    return ready


class PublishedBusinessSteps:
    def __init__(self,execution,driver,*,components):
        from .published_upgrade_cleanup import PublishedCleanupExecution
        from .current_restored_application import RetainedDeploymentComponents
        if (not isinstance(execution,PublishedCleanupExecution) or not isinstance(driver,DockerService)
                or not isinstance(components,RetainedDeploymentComponents)
                or not isinstance(components.service,DockerService)
                or components.paths.get('service-control')!=components.service.root):
            raise ValueError('业务恢复需要独立当前收尾授权及固定驱动。')
        self.execution=execution;self.queue=execution.requests.queue;self.driver=driver;self.components=components
        self._service_root=components.service.root;self._network=components.service.network
        self._owner=components.service.labels['siteos.conversations.owner'];self._approved_driver=None
        with self.queue.store._write() as db:
            self._current(db);parent=self._parent(db)
            self.transition=transition_for(self.queue,db,parent)
            release,runtime=self.queue.catalog.driver(parse_approval(parent['approval_doc']))
            if driver.release.digest!=release.digest or driver.image!=runtime.image_id:
                raise ValueError('业务恢复不能使用其他驱动版本。')
            self._approved_driver=(release.digest,runtime.image_id)

    def _parent(self,db):
        return self.queue._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',
            [self.execution.row['upgrade_id']]).fetchone())

    def _current(self,db):
        version=self.execution._current(db);q=self.queue;row=self.execution.row
        if (self.driver.deployment_id!=version.deployment_id or self.driver.instance_id!=version.business_instance_id
                or self.driver.network_id!=version.network_id or self.driver.loopback_port!=version.loopback_port
                or self.components.version!=version or self.driver.root!=self._service_root
                or self.components.service.root!=self._service_root or self.components.paths.get('service-control')!=self._service_root
                or self.driver.network!=self._network or self.driver.labels['siteos.conversations.owner']!=self._owner
                or self._approved_driver is not None and (self.driver.release.digest,self.driver.image)!=self._approved_driver):
            raise InstallConflict('业务恢复驱动不属于当前部署、网络和本机控制根。')
        if q.authority is None:raise PermissionError('恢复业务需要独立Root授权。')
        q.authority.require_intent(db,version,row['actor_hash'],row['session_hash'],
            action='restore_business',target_release=version.release_digest,original_id=row['upgrade_id'])
        return version

    def check(self):
        with self.queue.store._write() as db:return self._current(db)

    def state(self,db):
        parent=self._parent(db)
        return business_ready(self.queue,db,parent),published_business_records(self.queue,db,parent)

    def record(self,db,action):
        return authenticated_upgrade_step(self.queue,db,self._parent(db),self.name(action))

    def name(self,action):
        if action not in ('restore','inspect'):raise ValueError('业务恢复只能写固定步骤。')
        return 'business_'+action+'_'+self.execution.row['id']

    def job(self,action):
        self.name(action)
        return BusinessMaintenanceJob(self.driver,self.transition,action=action,
            **({'attempt_id':self.execution.row['id']} if action=='restore' else {'inspection_id':self.execution.row['id']}))

    def _audit(self,db,parent,name):
        row=self.execution.row
        value={'writer_id':row['id'],'writer_hash':row['input_hash'],'actor_hash':row['actor_hash'],
            'session_hash':row['session_hash'],'head':row['expected_head'],
            'record':authenticated_upgrade_step(self.queue,db,parent,name)}
        document=_encoded(value).decode()
        db.execute('INSERT OR REPLACE INTO application_upgrade_published_write VALUES(?,?,?,?)',[
            row['id'],name,document,self.queue._mac(b'application-upgrade-published-write-v1\0',{'document':document})])

    def intent(self,action):
        job=self.job(action);name=self.name(action);q=self.queue
        document=_encoded({'name':job.name,'image_id':self.driver.image,'action':action,
            'execution_id':self.execution.row['id'],
            'transition_hash':hashlib.sha256(self.transition.document()).hexdigest()}).decode()
        with q.store._write() as db:
            self._current(db);parent=self._parent(db);existing=authenticated_upgrade_step(q,db,parent,name)
            if existing is not None:
                if existing['contract_doc']!=document:raise InstallConflict('原业务恢复意图不可替换。')
                return job
            digest=q._mac(b'application-upgrade-step-v1\0',{'input_hash':parent['input_hash'],'step':name,'contract_doc':document})
            db.execute('INSERT INTO application_upgrade_step(request_id,step,contract_doc,contract_hash) VALUES(?,?,?,?)',[
                parent['id'],name,document,digest]);self._audit(db,parent,name)
        return job

    def observe(self,action,identity):
        if not isinstance(identity,str) or len(identity)!=64 or any(c not in '0123456789abcdef' for c in identity):
            raise ValueError('业务恢复CID无效。')
        q=self.queue;name=self.name(action)
        with q.store._write() as db:
            version=self._current(db);parent=self._parent(db);row=authenticated_upgrade_step(q,db,parent,name)
            if row is None or row['container_id'] not in (None,identity):raise InstallConflict('业务恢复CID不能替换或补造意图。')
            old=authenticated_upgrade_step(q,db,parent,'old_application')
            if identity in (version.container_id,(old or {}).get('contract',{}).get('container_id')) or db.execute('SELECT 1 FROM application_upgrade_step WHERE request_id=? AND step!=? AND container_id=?',
                    [parent['id'],name,identity]).fetchone():raise InstallConflict('业务恢复不能采用其他阶段的CID。')
            digest=q._mac(b'application-upgrade-observation-v1\0',{'contract_hash':row['contract_hash'],'container_id':identity})
            db.execute('UPDATE application_upgrade_step SET container_id=?,observation_hash=? WHERE request_id=? AND step=?',[
                identity,digest,parent['id'],name]);self._audit(db,parent,name)

    def result(self,action,value):
        value=self.job(action).receipt({'maintenance':value})['maintenance'];t=self.transition
        if (value['release_digest'],value['epoch'])!=(t.to_release,t.to_epoch):raise ValueError('业务恢复只接受当前已发布的native代次。')
        q=self.queue;name=self.name(action)
        with q.store._write() as db:
            self._current(db);parent=self._parent(db);row=authenticated_upgrade_step(q,db,parent,name)
            closed=original_business_states(q,db,parent)['close']
            if any(value[k]!=closed[k] for k in ('snapshot_hash','accounts')):
                raise ValueError('业务恢复没有沿用原渠道快照。')
            document=_encoded(value).decode()
            if row is None or row['container_id'] is None or row['result_doc'] not in (None,document):
                raise InstallConflict('业务恢复缺少原CID或正在覆盖旧结果。')
            digest=q._mac(b'application-upgrade-step-result-v1\0',{'contract_hash':row['contract_hash'],
                'result_doc':document,'container_id':row['container_id']})
            db.execute('UPDATE application_upgrade_step SET result_doc=?,result_hash=? WHERE request_id=? AND step=?',[
                document,digest,parent['id'],name]);self._audit(db,parent,name)


def restore_original_business(steps,environment,*,verify):
    """Finish this published head; unknown earlier effects are read, not replayed.

    The full physical observer must retain all prior children and prove none
    is still executing. A new explicit cleanup request supplies a new attempt
    identity. A readonly observation may prove an earlier lost restore reply.
    """
    from .compensation_business_steps import CompensationBusinessSteps
    if not isinstance(steps,(PublishedBusinessSteps,CompensationBusinessSteps)) or not isinstance(environment,dict) or not callable(verify):
        raise ValueError('业务恢复需要原执行器、私有环境和完整资源检查。')
    q=steps.queue
    def state():
        with q.store._write() as db:
            steps._current(db)
            return steps.state(db)
    steps.check();verify();ready,previous=state()
    if ready:return
    def run(action):
        job=steps.intent(action)
        with q.store._write() as db:
            steps._current(db)
            original=steps.record(db,action)
        if original['result'] is not None:return original['result']
        if original['container_id'] is not None:
            raise InstallConflict('原业务子任务结果未知；使用新授权尝试只读核对，未重新启动原CID。')
        def created(identity):
            steps.observe(action,identity);steps.check();verify();steps.check()
        steps.check();verify()
        result=job.run(environment,on_created=created)['maintenance']
        steps.result(action,result);steps.check();verify()
        return result
    if previous:
        observed=run('inspect')
        if state()[0]:return
        if observed['state']!='closed':raise InstallConflict('原业务并未确认仍关闭，未推断可以重试恢复。')
    run('restore')
    if not state()[0]:raise InstallConflict('原业务尚无当前版本的恢复凭据。')
