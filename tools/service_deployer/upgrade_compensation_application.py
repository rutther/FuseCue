"""A new approved-old-image application after a committed native reversal.

No old CID is restarted, no backup is restored and no version is published.
The original full peak and native metadata peak remain held; this generation
has an additional authenticated metadata reservation until publication cleanup.
"""
from dataclasses import dataclass,field
import hashlib,json,uuid

from .application_versions import ApplicationVersion
from .capacity import CapacityError
from .local_application import LocalApplication
from .managed_application_upgrade import ManagedApplicationUpgrade
from .secrets_store import DeploymentSecrets
from .state import InstallConflict
from .upgrade_catalog import parse_approval
from .upgrade_compensation_native import native_parts,require_root


@dataclass(frozen=True)
class CompensationApplicationParts:
    execution:object=field(repr=False)
    native:object=field(repr=False)
    service:object=field(repr=False)
    environments:dict=field(repr=False)
    contract:dict=field(repr=False)

    @property
    def label(self):return 'application-compensation-env:'+self.execution.row['operation_id']

    def token(self,step,grant):
        return self.execution.operations._mac(b'application-capacity-token',
            {'input':step['authentication'],'grant':grant['authentication']})

    def claim(self,*,required=True):
        e=self.execution;o=e.operations;ledger=o.queue.coordinator.capacity
        with o.store._write() as db:
            plan,current=e._current(db);step=o._steps(db,plan).get('application')
            if step is None or step['contract']!=self.contract:raise CapacityError('补偿应用容量合同不同。')
            creator=o._grant(db,step['input']['grant_id'])
            grants=[o._grant(db,r[0]) for r in db.execute('SELECT id FROM upgrade_compensation_grant WHERE operation_id=?',[plan['id']])]
        with ledger._write() as db:
            ledger._metadata(db);raw=db.execute('SELECT * FROM capacity_claim WHERE operation_id=?',[self.contract['capacity_id']]).fetchone()
            if raw is None:
                if required or step['container_id'] is not None:raise CapacityError('补偿应用原预留缺失。')
                return None
            row=dict(raw);owners=[g for g in grants if g['root_epoch']==row['epoch']
                and g['input']['operation_auth']==plan['authentication']
                and row['token_hash']==hashlib.sha256(self.token(step,g).encode()).hexdigest()]
            if (row['state']!='active' or row['cursor']!=0 or row['instance_id']!=plan['deployment_id']
                    or row['epoch']<creator['root_epoch'] or row['epoch']>current['root_epoch'] or len(owners)!=1
                    or json.loads(row['plan'])!=self.contract['capacity']['plan']
                    or hashlib.sha256(row['plan'].encode()).hexdigest()!=row['fingerprint']):
                raise CapacityError('补偿应用预留不属于原合同和授权链。')
            ledger._samples(json.loads(row['plan']),self.native.registry)
        e.check();return row

    def admit(self):
        self.claim(required=False);self.native.check_runtime();e=self.execution;o=e.operations
        with o.store._write() as db:
            plan,grant=e._current(db);step=o._steps(db,plan)['application']
        held=o.queue.coordinator.capacity.reserve(self.native.registry,self.contract['capacity_id'],grant['root_epoch'],
            self.token(step,grant),self.contract['capacity']['budget'])
        e.check();o.queue.coordinator.capacity.check(held,self.native.registry);return held


def application_parts(execution,context,producer,registry,*,require_saved=False):
    plan=execution.check();old=ApplicationVersion(**plan['input']['original_version'])
    if context.version!=old:raise InstallConflict('补偿应用来源不是原已发布部署。')
    approval=parse_approval(json.dumps(plan['input']['reverse_approval']))
    release,runtime=execution.operations.queue.catalog.target(approval)
    if release.digest!=old.release_digest or runtime.image_id!=old.image_id:
        raise InstallConflict('补偿应用必须使用原已批准的旧版本镜像。')
    service=ManagedApplicationUpgrade._service(context.service,release,runtime,generation=plan['id'])
    service.release.revalidate();service._validate_image();service._validate_network()
    environments={name:dict(context.environments[name]) for name in ('runtime','migration')}
    if any(values['CONVERSATIONS_RELEASE_DIGEST']!=old.release_digest for values in environments.values()):
        raise InstallConflict('补偿应用私有环境没有绑定原已知版本。')
    native=native_parts(execution,context,producer,registry)
    contract={'name':service.name,'image_id':old.image_id,'release_digest':old.release_digest,'generation_id':plan['id'],
        'environment_hash':execution.operations.queue._mac(b'application-upgrade-environment-v1\0',{'environment':environments['runtime']}),
        'capacity_id':str(uuid.uuid5(uuid.UUID(plan['id']),'compensated-application')),'capacity':native.contract['capacity']}
    parts=CompensationApplicationParts(execution,native,service,environments,contract)
    saved=DeploymentSecrets(execution.operations.store,execution.operations.queue.coordinator.key).get(parts.label)
    if saved is not None and saved!=environments or require_saved and saved is None:
        raise InstallConflict('原补偿应用环境缺失或变化，不覆盖旧记录。')
    return parts


@dataclass(frozen=True)
class CompensationApplicationResource:
    parts:CompensationApplicationParts=field(repr=False)
    container_id:str|None
    status:str|None
    health:dict|None=field(repr=False)


def application_resource(execution,context,producer,registry,phase,*,candidate_id=None):
    if phase not in ('awaiting_create','before_start','after_start','current','discover'):raise ValueError('未知补偿应用阶段。')
    if (phase=='discover')!=(candidate_id is not None):raise ValueError('应用发现只能使用明确候选阶段。')
    parts=application_parts(execution,context,producer,registry,require_saved=phase!='awaiting_create')
    step=execution.step('application')
    if step is None or step['contract']!=parts.contract:raise InstallConflict('补偿应用原意图不同。')
    actual=LocalApplication(parts.service).inspect(parts.environments['runtime'],allow_created=True)
    if phase=='awaiting_create':
        if step['container_id'] is not None or actual is not None or step['result'] is not None:
            raise InstallConflict('补偿应用创建结果未知，先核对原CID，不能按名称认领或重建。')
        parts.claim(required=False)
        return CompensationApplicationResource(parts,None,None,None)
    if phase=='discover' and (step['container_id'] is not None or step['result'] is not None):
        raise InstallConflict('应用发现不能覆盖已有观察或完成结果。')
    if actual is None or actual['Id']!=(candidate_id if phase=='discover' else step['container_id']):
        raise InstallConflict('原补偿应用的精确CID未知或已变化。')
    parts.claim();status=actual['State']['Status'];health=None
    if (status not in ('created','running','exited') or actual['State']['Running'] is not (status=='running')
            or phase=='before_start' and status!='created' or phase=='after_start' and status!='running'):
        raise InstallConflict('原补偿应用不处于明确的未启动或运行阶段。')
    if phase=='discover' and status not in ('created','running'):raise InstallConflict('发现不能重启已退出的补偿应用。')
    if status=='running':
        health=parts.service.health(container_id=actual['Id'])
        if health!={'status':'ready','instance_id':context.version.business_instance_id,'release_digest':context.version.release_digest}:
            raise InstallConflict('原补偿应用健康身份未知，不重启、不发布。')
    if step['result'] is not None and (status!='running' or step['result']!={'container_id':actual['Id'],'health':health}):
        raise InstallConflict('原补偿应用完成记录与当前健康状态不同。')
    return CompensationApplicationResource(parts,actual['Id'],status,health)


class CompensationApplicationDriver:
    def __init__(self,native_driver):
        from .upgrade_compensation_native import CompensationNativeDriver
        if not isinstance(native_driver,CompensationNativeDriver):raise ValueError('补偿应用需要真实反向转换执行器。')
        self.native,self.inspector=native_driver,native_driver.inspector

    def start(self,execution):
        require_root();execution.check();step=execution.step('application')
        phase=None if step is None else 'awaiting_create' if step['container_id'] is None else 'current'
        if step is None:
            scene=self.inspector.inspect(execution,reverse_phase='after_reverse')
        else:scene=self.inspector.inspect_application_readback(execution,application_phase=phase)
        parts=application_parts(execution,scene.components,self.inspector.producer,scene.registry)
        if step is not None and step['contract']!=parts.contract:raise InstallConflict('原补偿应用合同已变化。')
        state=scene.observation.compensated_application_state
        if state=='exited':raise InstallConflict('原补偿应用已退出，需要明确恢复，不能自动重启。')
        if state!='running':
            # All future writes admit the original retained full peak plus
            # this generation's extra Docker/control metadata before sealing.
            self.native.stop._peak(execution,scene);parts.native.capacity()
            execution.intent('application',parts.contract);held=parts.admit()
            vault=DeploymentSecrets(execution.operations.store,execution.operations.queue.coordinator.key)
            saved=vault.get_or_create(parts.label,lambda:parts.environments)
            if saved!=parts.environments:raise InstallConflict('原补偿应用环境已变化。')
            ledger=execution.operations.queue.coordinator.capacity
            def current():execution.check();parts.native.check_runtime();ledger.check(held,parts.native.registry)
            def before(identity):
                if execution.step('application')['container_id']!=identity:raise InstallConflict('补偿应用启动CID不同。')
                observed=self.inspector.inspect(execution,reverse_phase='after_reverse',application_phase='before_start')
                self.native.stop._peak(execution,observed);current()
            app=LocalApplication(parts.service)
            step=execution.step('application')
            if step['container_id'] is None:
                # Verify no physical child appeared after the intent/env write.
                self.inspector.inspect(execution,reverse_phase='after_reverse',application_phase='awaiting_create')
                def created(identity):execution.observe('application',identity);before(identity)
                app.start_new(parts.environments['runtime'],check_current=current,on_created=created)
            else:app.start_existing(parts.environments['runtime'],step['container_id'],check_current=current,before_start=before)
        # Actual completed work can save its bounded result even if admitting
        # a new future peak is impossible. No app mutation occurs in this path.
        scene=self.inspector.inspect_application_readback(execution,application_phase='after_start')
        identity=scene.observation.compensated_application_id
        health=parts.service.health(container_id=identity)
        if health!={'status':'ready','instance_id':scene.components.version.business_instance_id,
                'release_digest':scene.components.version.release_digest}:
            raise InstallConflict('保存补偿应用结果前健康身份变化，未写入不可变完成记录。')
        parts.native.check_runtime();parts.claim();execution.result('application',{'container_id':identity,'health':health})
        return self.inspector.inspect_application_readback(execution,application_phase='after_start')
