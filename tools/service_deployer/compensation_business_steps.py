"""Original switch restoration after a published compatible compensation.

Restoration belongs to a fresh cleanup writer with an independent
restore_business scope. Its journal never changes original upgrade material
or the already committed compensation publication.
"""
import hashlib,hmac,json

from .application_upgrades import authenticated_upgrade_step
from .application_versions import ApplicationVersion,_digest
from .backup_requests import _encoded,_identity
from .business_maintenance import compensation_transition,parse_business_state
from .business_maintenance_job import BusinessMaintenanceJob
from .managed_application_upgrade import ManagedApplicationUpgrade
from .published_business_steps import original_business_states
from .release import CHANNEL_SWITCH_MAINTENANCE_CAPABILITY
from .secrets_store import DeploymentSecrets
from .state import InstallConflict
from .upgrade_catalog import parse_approval
from .upgrade_contract import parse_transition


def _hash(value):return hashlib.sha256(_encoded(value)).hexdigest()


def _metadata_binding(queue,db,pub):
    """Authenticated original facts, without catalog or lifecycle access."""
    parent=queue._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[pub['original_id']]).fetchone())
    approval=parse_approval(parent['approval_doc'])
    close=authenticated_upgrade_step(queue,db,parent,'business_close')
    if close is None:return None
    original=parse_transition(_encoded(pub['original_transition']))
    if ((original.from_release,original.to_release,original.mode,original.reverts)
            !=(approval.from_release,approval.to_release,parent['mode'],parent['reverts'])):
        raise InstallConflict('补偿原业务转换与认证的原升级合同不同。')
    reverse=compensation_transition(original,parse_transition(_encoded(pub['compensation_transition'])))
    version=ApplicationVersion(**pub['version'])
    if (reverse.request_id!=pub['operation_id'] or version.generation_id!=reverse.request_id
            or (version.release_digest,version.pg_epoch)!=(reverse.to_release,reverse.to_epoch)):
        raise InstallConflict('原业务恢复没有绑定该已发布反向版本。')
    snapshot=original_business_states(queue,db,parent,transition=original)['close']
    return parent,original,reverse,snapshot,approval


def binding(queue,db,pub):
    """Live driver binding; metadata facts never replace this capability gate."""
    parent=queue._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[pub['original_id']]).fetchone())
    source,runtime=queue.catalog.driver(parse_approval(parent['approval_doc']))
    bound=_metadata_binding(queue,db,pub)
    if bound is None:
        if CHANNEL_SWITCH_MAINTENANCE_CAPABILITY in source.capabilities:
            raise InstallConflict('补偿原业务缺少关闭记录，不能当成旧版本。')
        return None
    parent,original,reverse,snapshot,_=bound
    return parent,original,reverse,snapshot,source,runtime


class CompensationBusinessRecords:
    def __init__(self,queue):self.queue=queue

    def mac(self,purpose,value):return self.queue._mac(b'compensation-business-'+purpose+b'-v1\0',value)

    def rows(self,db,pub):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='upgrade_compensation_business_step'").fetchone():return {}
        raw=db.execute('SELECT * FROM upgrade_compensation_business_step WHERE operation_id=? ORDER BY rowid',[pub['operation_id']]).fetchall()
        if len(raw)>128:raise InstallConflict('补偿业务子任务超过有界范围。')
        if not raw:return {}
        bound=_metadata_binding(self.queue,db,pub)
        if bound is None:raise InstallConflict('旧版本补偿出现未知业务子任务。')
        from .compensation_cleanup import CleanupRecords
        parent,original,reverse,snapshot,approval=bound;result={};ids=set()
        image=approval.to_image if approval.mode=='upgrade' else approval.from_image
        for value in raw:
            row=dict(value);doc=row['document']
            if (not isinstance(doc,str) or len(doc.encode())>65536 or not hmac.compare_digest(
                    row['authentication'] or '',self.mac(b'intent',{'document':doc}))):
                raise InstallConflict('补偿业务意图无法认证。')
            v=json.loads(doc);writer=CleanupRecords(self.queue).request(db,row['writer_id']);action=row['action']
            if (set(v)!={'operation_id','publication_hash','writer_id','writer_auth','contract'}
                    or _encoded(v).decode()!=doc or action not in ('restore','inspect')
                    or (v['operation_id'],v['writer_id'],v['writer_auth'])!=(pub['operation_id'],writer['id'],writer['authentication'])
                    or v['publication_hash']!=_hash(pub) or writer['operation_id']!=pub['operation_id']
                    or writer['input']['publication_hash']!=_hash(pub)
                    or writer['input'].get('restore_business_requested') is not True
                    or writer['status'] not in ('running','needs_recovery','succeeded')):
                raise InstallConflict('补偿业务意图不属于原发布和已领取的恢复授权。')
            contract=v['contract'];identity=_identity(writer['id'])
            expected_name='siteos-cv-job-'+hashlib.sha256((original.request_id+':business_'+action+
                (':'+identity if action=='inspect' else '')+':compensation:'+reverse.request_id+
                (':attempt:'+identity if action=='restore' else '')).encode()).hexdigest()[:24]
            if (not isinstance(contract,dict) or set(contract)!={'name','image_id','action','execution_id','transition_hash','compensation_hash','environment_hash','capacity'}
                    or contract['name']!=expected_name or contract['image_id']!=image
                    or contract['action']!=action or contract['execution_id']!=identity
                    or contract['transition_hash']!=hashlib.sha256(original.document()).hexdigest()
                    or contract['compensation_hash']!=hashlib.sha256(reverse.document()).hexdigest()
                    or not _digest(contract['environment_hash'])):
                raise InstallConflict('补偿业务子任务不是原固定双转换和驱动。')
            cid=row['container_id'];outcome=None
            if cid is None:
                if any(row[k] is not None for k in ('observation_auth','result_doc','result_auth')):
                    raise InstallConflict('补偿业务未知CID不能带有结果。')
            elif (not _digest(cid) or cid in ids or not hmac.compare_digest(row['observation_auth'] or '',
                    self.mac(b'cid',{'intent':row['authentication'],'container_id':cid}))):
                raise InstallConflict('补偿业务CID重复或无法认证。')
            else:ids.add(cid)
            from .compensation_business_discovery import read_discovery
            discovered=read_discovery(self,db,pub,row,writer)
            if discovered is not None:
                cid=json.loads(discovered['document'])['observed_container_id']
                if cid in ids:raise InstallConflict('发现的补偿业务CID重复使用其他任务。')
                ids.add(cid);row={**row,'container_id':cid}
            if row['result_doc'] is not None:
                if not hmac.compare_digest(row['result_auth'] or '',self.mac(b'result',{
                        'intent':row['authentication'],'container_id':cid,'document':row['result_doc']})):
                    raise InstallConflict('补偿业务结果无法认证。')
                outcome=parse_business_state(original,json.loads(row['result_doc']),action=action,compensation=reverse)
                if any(outcome[k]!=snapshot[k] for k in ('snapshot_hash','accounts')):
                    raise InstallConflict('补偿业务恢复替换了原渠道快照。')
            elif row['result_auth'] is not None:raise InstallConflict('补偿业务结果认证不完整。')
            from .compensation_business_capacity import claim,read_completion
            owned=claim(self,{**row,'contract':contract},writer)
            completion=read_completion(self,db,pub,{**row,'contract':contract},owned)
            result[(writer['id'],action)]={**row,'contract':contract,'result':outcome,'discovery':discovered,
                'capacity_claim':owned,'capacity_completion':completion}
        return result

    def ready(self,db,pub):
        # Actual admission retains the signed driver/capability check, even
        # when there are no child rows or the old journal lacks close intent.
        bound=binding(self.queue,db,pub)
        if bound is None:
            self.rows(db,pub);return True
        return self.restoration_fact(db,pub)

    def restoration_fact(self,db,pub):
        """Historical proof only; caller must authenticate its publication.

        Used by an already authenticated cleanup-completion reader. It grants
        no maintenance authority and does not load a live runtime catalog.
        """
        if _metadata_binding(self.queue,db,pub) is None:
            self.rows(db,pub);return True
        return any(row['result'] is not None and row['result']['state']=='restored' for row in self.rows(db,pub).values())


class CompensationBusinessSteps:
    def __init__(self,execution,*,components):
        from .compensation_cleanup import CleanupExecution
        from .current_restored_application import RetainedDeploymentComponents
        if not isinstance(execution,CleanupExecution) or not isinstance(components,RetainedDeploymentComponents):
            raise ValueError('补偿业务恢复需要当前独立收尾授权及真实部署资源。')
        self.execution=execution;self.queue=execution.requests.queue;self.components=components
        self.records=CompensationBusinessRecords(self.queue)
        with self.queue.store._write() as db:
            _,pub=execution._current(db);bound=binding(self.queue,db,pub)
        if bound is None:raise InstallConflict('此旧版本补偿没有需要恢复的原开关。')
        parent,self.transition,self.compensation,self.snapshot,source,runtime=bound
        self.publication=pub;self.version=ApplicationVersion(**pub['version'])
        if components.version!=self.version or components.paths.get('service-control')!=components.service.root:
            raise InstallConflict('补偿恢复资源不属于该当前版本和控制根。')
        self.driver=ManagedApplicationUpgrade._service(components.service,source,runtime)
        saved=DeploymentSecrets(self.queue.store,self.queue.coordinator.key).get('application-upgrade-env:'+parent['id'])
        if not isinstance(saved,dict) or not isinstance(saved.get('migration'),dict):raise InstallConflict('补偿业务缺少原分离角色环境。')
        self.environment=dict(saved['migration']);self.environment_hash=self.records.mac(b'environment',{'environment':self.environment})
        self._driver=(self.driver.root,self.driver.image,self.driver.network,self.driver.network_id,self.driver.instance_id,
            self.driver.loopback_port,self.driver.labels['siteos.conversations.owner'])

    def _current(self,db):
        current,pub=self.execution._current(db)
        if (pub!=self.publication or self.components.version!=self.version
                or self.driver.deployment_id!=self.version.deployment_id
                or self.driver.instance_id!=self.version.business_instance_id
                or self.driver.network_id!=self.version.network_id or self.driver.loopback_port!=self.version.loopback_port
                or self.components.paths.get('service-control')!=self.components.service.root
                or (self.driver.root,self.driver.image,self.driver.network,self.driver.network_id,self.driver.instance_id,
                    self.driver.loopback_port,self.driver.labels['siteos.conversations.owner'])!=self._driver
                or self.driver.root!=self.components.service.root
                or self.records.mac(b'environment',{'environment':self.environment})!=self.environment_hash):
            raise InstallConflict('补偿业务版本、驱动、控制根或私有环境变化。')
        if self.queue.authority is None:raise PermissionError('补偿业务恢复需要独立Root作用域。')
        value=current['input']
        if value.get('restore_business_requested') is not True:raise PermissionError('当前请求只确认了收尾，未确认恢复业务。')
        self.queue.authority.require_intent(db,self.version,value['actor_hash'],value['session_hash'],
            action='restore_business',target_release=self.version.release_digest,original_id=pub['original_id'])
        return self.version

    def check(self):
        with self.queue.store._write() as db:return self._current(db)

    def name(self,action):
        if action not in ('restore','inspect'):raise ValueError('补偿业务只有固定恢复和只读核对。')
        return self.execution.row['id'],action

    def job(self,action):
        self.name(action)
        job=BusinessMaintenanceJob(self.driver,self.transition,action=action,compensation=self.compensation,
            **({'attempt_id':self.execution.row['id']} if action=='restore' else {'inspection_id':self.execution.row['id']}))
        job.environment=dict(self.environment);return job

    def state(self,db):return self.records.ready(db,self.publication),self.records.rows(db,self.publication)

    def record(self,db,action):return self.records.rows(db,self.publication).get(self.name(action))

    def intent(self,action):
        job=self.job(action);q=self.queue
        from .compensation_business_capacity import plan,token
        capacity,physical=plan(self,action)
        contract={'name':job.name,'image_id':self.driver.image,'action':action,'execution_id':self.execution.row['id'],
            'transition_hash':hashlib.sha256(self.transition.document()).hexdigest(),
            'compensation_hash':hashlib.sha256(self.compensation.document()).hexdigest(),'environment_hash':self.environment_hash,
            'capacity':capacity}
        writer=self.execution.row
        document=_encoded({'operation_id':self.publication['operation_id'],'publication_hash':_hash(self.publication),
            'writer_id':writer['id'],'writer_auth':writer['authentication'],'contract':contract}).decode()
        with q.store._write() as db:
            self._current(db);existing=self.record(db,action)
            if existing is not None:
                if existing['document']!=document:raise InstallConflict('补偿业务原意图不可替换。')
            else:
                if len(self.records.rows(db,self.publication))>=128:raise InstallConflict('补偿业务恢复已达有界尝试上限。')
                db.execute('INSERT INTO upgrade_compensation_business_step(operation_id,writer_id,action,document,authentication) VALUES(?,?,?,?,?)',
                    [self.publication['operation_id'],writer['id'],action,document,self.records.mac(b'intent',{'document':document})])
            existing=self.record(db,action)
        self.check()
        grant=q.coordinator.capacity.reserve(physical,capacity['id'],writer['root_epoch'],
            token(self.records,existing,writer),capacity['budget'])
        self.check();q.coordinator.capacity.check(grant,physical)
        return job

    def observe(self,action,identity):
        if not _digest(identity):raise ValueError('补偿业务需要精确CID。')
        with self.queue.store._write() as db:
            self._current(db);row=self.record(db,action)
            if row is None or row['container_id'] not in (None,identity):raise InstallConflict('补偿业务意图缺失或CID变化。')
            if row['container_id']==identity:return
            from .retained_compensations import read_history,resource_ids
            old=ApplicationVersion(**self.queue.compensations._plan(db,self.publication['operation_id'])['input']['original_version'])
            frame=read_history(self.queue,db,self.version)
            excluded=set(resource_ids(frame,old))|{self.version.container_id,self.components.database_id}
            if identity in excluded:raise InstallConflict('补偿业务不能采用其他资源CID。')
            if any(r['container_id']==identity for key,r in self.records.rows(db,self.publication).items() if key!=self.name(action)):
                raise InstallConflict('补偿业务不能重复采用另一子任务CID。')
            db.execute('UPDATE upgrade_compensation_business_step SET container_id=?,observation_auth=? WHERE operation_id=? AND writer_id=? AND action=?',
                [identity,self.records.mac(b'cid',{'intent':row['authentication'],'container_id':identity}),
                 self.publication['operation_id'],self.execution.row['id'],action])

    def result(self,action,value):
        value=self.job(action).receipt({'maintenance':value})['maintenance'];document=_encoded(value).decode()
        if any(value[k]!=self.snapshot[k] for k in ('snapshot_hash','accounts')):raise ValueError('补偿恢复必须使用原开关快照。')
        with self.queue.store._write() as db:
            self._current(db);row=self.record(db,action)
            if row is None or row['container_id'] is None or row['result_doc'] not in (None,document):
                raise InstallConflict('补偿业务结果缺少CID或覆盖旧结果。')
            db.execute('UPDATE upgrade_compensation_business_step SET result_doc=?,result_auth=? WHERE operation_id=? AND writer_id=? AND action=?',
                [document,self.records.mac(b'result',{'intent':row['authentication'],'container_id':row['container_id'],'document':document}),
                 self.publication['operation_id'],self.execution.row['id'],action])


def inspect_resources(queue,frame,driver,environment):
    """Retain all current/prior restore children without replay or adoption."""
    original=parse_transition(_encoded(frame.publication['original_transition']))
    reverse=parse_transition(_encoded(frame.publication['compensation_transition']))
    records=CompensationBusinessRecords(queue);states={};names=set()
    for row in frame.business_steps:
        action=row['action'];writer=row['writer_id'];contract=row['contract']
        job=BusinessMaintenanceJob(driver,original,action=action,compensation=reverse,
            **({'attempt_id':writer} if action=='restore' else {'inspection_id':writer}))
        job.environment=dict(environment)
        if (contract['name']!=job.name or contract['image_id']!=driver.image
                or contract['environment_hash']!=records.mac(b'environment',{'environment':environment})):
            raise InstallConflict('补偿业务保留任务不是原驱动和分离角色环境。')
        from .compensation_business_capacity import registry
        if row['capacity_claim'] is not None:
            registry(records,row,driver)
        names.add(job.name);identity=row['container_id']
        if identity is None:
            if job._inspect(job.name) is not None:raise InstallConflict('补偿业务创建结果未知，必须先查回CID。')
            continue
        if row['result'] is not None:
            actual=job.inspected();job.receipt({'maintenance':row['result']})
            if actual['State'].get('ExitCode')!=0:raise InstallConflict('补偿业务成功回执与实际退出状态不同。')
        else:
            try:actual=job.inspected(allow_created=True)
            except ValueError:actual=job.inspected_terminal()
        status=actual['State']['Status']
        if (actual['Id']!=identity or status not in ('created','exited') or actual['State']['Running'] is not False
                or identity in states):raise InstallConflict('补偿业务保留任务仍活跃、CID变化或重复。')
        states[identity]=(status,False)
    return states,names


def require_write_contract(execution,db,parent,name,contract):
    """Six-step compensation writes use the existing fixed three contracts.

    The published restore executor is now present; malformed internal intents
    still cannot turn that support into an arbitrary write journal.
    """
    o=execution.operations;plan,_=execution._current(db)
    original=parse_transition(_encoded(plan['input']['original_transition']))
    original_business_states(o.queue,db,parent,transition=original)
    fields={'stop_target':{'container_id','name','image_id','original_id','environment_hash'},
        'database':{'name','image_id','transition_hash','environment_hash','capacity'},
        'application':{'name','image_id','release_digest','generation_id','environment_hash','capacity_id','capacity'}}
    if set(contract)!=fields[name] or not _digest(contract.get('environment_hash')):
        raise InstallConflict('业务补偿写入必须使用完整固定合同。')
    approval=parse_approval(parent['approval_doc'])
    if name=='stop_target':
        target=authenticated_upgrade_step(o.queue,db,parent,'new_application')
        if target is None or (contract['container_id'],contract['original_id'],contract['image_id'])!=(
                target['container_id'],parent['id'],approval.to_image):raise InstallConflict('业务补偿停止没有绑定原目标。')
    elif name=='database':
        if (contract['transition_hash']!=hashlib.sha256(o._transition(plan).document()).hexdigest()
                or contract['image_id']!=o.queue.catalog.driver(approval)[1].image_id
                or not isinstance(contract['capacity'],dict)):raise InstallConflict('业务补偿native合同不同。')
    elif (contract['generation_id']!=plan['id'] or contract['release_digest']!=original.from_release
            or contract['image_id']!=plan['input']['original_version']['image_id']
            or not isinstance(contract['capacity'],dict)):
        raise InstallConflict('业务补偿应用没有绑定原版本和新代次。')
