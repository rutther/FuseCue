"""Fixed reverse-native stage and its additional, separately retained budget.

The original upgrade, backup, logical native identity and full peak stay intact.
Created reverse children may start once under a fresh grant; exited children
without an authenticated receipt require readonly reconciliation, never replay.
No application is started and no version/public capability is published here.
"""
from dataclasses import dataclass,field
import hashlib,json,os
from pathlib import Path

from .capacity import CapacityError,PHASES
from .application_versions import ApplicationVersion
from .current_restored_application import RetainedDeploymentComponents
from .managed_application_upgrade import ManagedApplicationUpgrade
from .state import InstallConflict
from .storage import StorageRegistry
from .upgrade_catalog import parse_approval
from .upgrade_compensation_state import CompensationExecution
from .upgrade_job import UpgradeJob
from .upgrade_native_inspection import runtime_root

MB=1024**2


def require_root():
    if os.name!='posix' or os.geteuid()!=0:raise ValueError('原生补偿仅由Linux部署管理员执行。')


@dataclass(frozen=True)
class CompensationNativeParts:
    execution:CompensationExecution=field(repr=False)
    job:object=field(repr=False)
    environment:dict=field(repr=False)
    registry:StorageRegistry=field(repr=False)
    contract:dict=field(repr=False)

    def _token(self,grant):
        return self.execution.operations._mac(b'capacity-token',{'operation':grant['input']['operation_auth'],
            'grant':grant['authentication']})

    def capacity(self,*,required=True,check_space=True):
        if type(check_space) is not bool:raise ValueError('容量核对模式必须明确。')
        e=self.execution;o=e.operations;ledger=o.queue.coordinator.capacity
        with o.store._write() as db:
            plan,grant=e._current(db);step=o._steps(db,plan).get('database')
            if step is None or step['contract']!=self.contract:raise CapacityError('原反向任务容量意图不同。')
            rows=db.execute('SELECT id FROM upgrade_compensation_grant WHERE operation_id=?',[plan['id']]).fetchall()
            if len(rows)>64:raise CapacityError('原补偿容量授权历史超过有界范围。')
            creators=[o._grant(db,row['id']) for row in rows]
        with ledger._write() as db:
            ledger._metadata(db)
            row=db.execute('SELECT * FROM capacity_claim WHERE operation_id=?',[plan['id']]).fetchone()
            if row is None:
                if required or step['container_id'] is not None:raise CapacityError('原反向任务额外预留缺失。')
                return None
            row=dict(row);value=self.contract['capacity']
            owners=[r for r in creators if r['input']['operation_auth']==plan['authentication']
                and r['root_epoch']==row['epoch'] and row['token_hash']==hashlib.sha256(self._token(r).encode()).hexdigest()]
            if (row['state']!='active' or row['cursor']!=0 or row['instance_id']!=plan['deployment_id']
                    or json.loads(row['plan'])!=value['plan']
                    or hashlib.sha256(row['plan'].encode()).hexdigest()!=row['fingerprint']
                    or len(owners)!=1 or row['epoch']>grant['root_epoch']
                    or ledger._plan(self.registry,value['budget'])!=value['plan']):
                raise CapacityError('额外预留不属于原补偿授权链或物理磁盘。')
            if check_space:ledger._space(db,row,self.registry)
            else:ledger._samples(json.loads(row['plan']),self.registry)
        e.check();return row

    def admit(self):
        require_root();self.capacity(required=False);self.check_runtime()
        e=self.execution;plan=e.check();ledger=e.operations.queue.coordinator.capacity
        grant=e.operations.grant(e.row['id'],actor_digest=e.row['input']['actor_hash'],session_digest=e.row['input']['session_hash'])
        # Public grant projection contains no capability. The token is derived
        # from the authenticated private grant and never enters browser output.
        with e.operations.store._write() as db:
            _,private=e._current(db)
        result=ledger.reserve(self.registry,plan['id'],grant['root_epoch'],self._token(private),self.contract['capacity']['budget'])
        e.check();ledger.check(result,self.registry);return result

    def check_runtime(self):
        self.execution.check()
        if runtime_root(self.job.service)!=self.contract['capacity']['runtime_root']:
            raise CapacityError('Docker元数据盘在准入后变化，未创建或启动原生任务。')


def native_parts(execution,context,producer,registry):
    if (not isinstance(execution,CompensationExecution) or not isinstance(context,RetainedDeploymentComponents)
            or not isinstance(registry,StorageRegistry) or context.version.deployment_id!=registry.target_instance
            or producer.capacity.coordinator is not execution.operations.queue.coordinator):
        raise ValueError('反向任务需要同一真实补偿身份及当前部署。')
    plan=execution.check()
    if context.version!=ApplicationVersion(**plan['input']['original_version']):raise InstallConflict('反向转换当前部署与原已发布版本不同。')
    approval=parse_approval(json.dumps(plan['input']['reverse_approval']))
    release,runtime=execution.operations.queue.catalog.driver(approval)
    service=ManagedApplicationUpgrade._service(context.service,release,runtime)
    service._validate_image();service._validate_network()
    environment={**context.environments['migration'],'CONVERSATIONS_RELEASE_DIGEST':release.digest}
    job=UpgradeJob(service,execution.transition);job.environment=dict(environment)
    device=runtime_root(service)
    if (set(device)!={'path','device','inode','mount_id'} or type(device['device']) is not int
            or type(device['inode']) is not int or not isinstance(device['mount_id'],str)):
        raise CapacityError('Docker元数据盘身份未知，不能创建反向任务。')
    extra=StorageRegistry(registry.target_instance,{**registry.roots,'runtime':Path(device['path'])})
    sample=extra.discover('runtime')
    if device!={'path':sample.path,'device':sample.device,'inode':sample.inode,'mount_id':sample.mount_id}:
        raise CapacityError('Docker元数据盘在容量核对期间变化。')
    peak={'control':{'bytes':producer.capacity.policy['control_peak_bytes'],'inodes':128},
        'ledger':{'bytes':8*MB,'inodes':128},'runtime':{'bytes':8*MB,'inodes':128}}
    budget={phase:peak if phase=='provision' else {} for phase in PHASES}
    contract={'name':job.name,'image_id':service.image,'transition_hash':hashlib.sha256(execution.transition.document()).hexdigest(),
        'environment_hash':execution.operations._mac(b'native-environment',environment),
        'capacity':{'runtime_root':device,'budget':budget,'plan':execution.operations.queue.coordinator.capacity._plan(extra,budget)}}
    return CompensationNativeParts(execution,job,environment,extra,contract)


@dataclass(frozen=True)
class CompensationReverseResource:
    parts:CompensationNativeParts=field(repr=False)
    container_id:str
    status:str
    side:str
    proof:object=None

    @property
    def transition(self):return self.parts.execution.transition


def reverse_resource(execution,context,producer,registry,phase,*,proofs=(),check_space=True,candidate_id=None):
    if phase not in ('before_reverse','after_reverse','pending_reverse','before_attempt','discover_reverse'):raise ValueError('未知补偿原生阶段。')
    from .application_versions import _digest
    discovery=phase=='discover_reverse'
    if discovery!=(_digest(candidate_id) if candidate_id is not None else False):raise ValueError('反向发现候选必须绑定明确只读阶段。')
    parts=native_parts(execution,context,producer,registry);step=execution.step('database')
    if step is None or (step['container_id'] is None and not discovery) or step['contract']!=parts.contract:
        raise InstallConflict('原反向任务合同或精确CID未知，必须先核对。')
    parts.capacity(check_space=check_space)
    proof=None
    if discovery:
        if step['container_id'] not in (None,candidate_id):raise InstallConflict('反向发现不能替换已知原CID。')
        actual=parts.job._inspect(parts.job.name)
        if actual is None or actual.get('Id')!=candidate_id:raise InstallConflict('原反向候选不存在或CID不同。')
        if actual['State']['Status']=='created':
            actual=parts.job.inspected(allow_created=True);status='created';state=actual['State']
            if (step['result'] is not None or state.get('Pid')!=0 or state.get('StartedAt')!='0001-01-01T00:00:00Z'
                    or type(actual.get('RestartCount')) is not int or actual['RestartCount']!=0):
                raise InstallConflict('原反向created候选不是从未启动的任务。')
        else:actual=parts.job.inspected_terminal();status='exited'
        if step['result'] is not None:parts.job.receipt({'status':'completed','action':'apply','transition':step['result']})
    elif phase in ('pending_reverse','before_attempt'):
        if phase=='before_attempt' and step['result'] is not None:raise InstallConflict('已有原转换结果，不能另起尝试。')
        actual=parts.job.inspected_terminal();status='exited'
    elif phase=='before_reverse':
        if step['result'] is not None:raise InstallConflict('原反向转换已有完成记录，不能再次执行。')
        actual=parts.job.inspected(allow_created=True);status='created'
    else:
        receipt=step['result']
        if receipt is None:
            committed=[p for p in proofs if p.outcome=='committed' and p.upgrade_id==execution.row['operation_id']
                and p.original_container_id==step['container_id']]
            if not committed:raise InstallConflict('原反向转换缺少已认证结果，不能按退出状态推断提交。')
            if len({p.initialization_fingerprint for p in committed if p.initialization_fingerprint is not None})>1:
                raise InstallConflict('原反向查询的初始化身份互相矛盾。')
            proof=committed[0];receipt=proof.transition_receipt
        actual=parts.job.inspected_terminal() if proof else parts.job.inspected();status='exited'
        parts.job.receipt({'status':'completed','action':'apply','transition':receipt})
    if actual['Id']!=(candidate_id if discovery else step['container_id']) or actual['State']['Status']!=status or actual['State']['Running'] is not False:
        raise InstallConflict('原反向任务不是准确的未启动或已完成CID，未重试。')
    side=('after' if step['result'] is not None else 'before' if status=='created' else 'either') if discovery else (
        'either' if phase=='pending_reverse' else 'before' if phase in ('before_reverse','before_attempt') else 'after')
    return CompensationReverseResource(parts,candidate_id if discovery else step['container_id'],status,side,proof)


class CompensationNativeDriver:
    def __init__(self,stop_driver):
        from .upgrade_compensation import CompensationDriver
        if not isinstance(stop_driver,CompensationDriver):raise ValueError('反向任务必须沿用真实原目标停止检查。')
        self.stop=stop_driver;self.inspector=stop_driver.inspector

    def apply(self,execution):
        require_root()
        if not isinstance(execution,CompensationExecution) or execution.operations.queue is not self.stop.queue:
            raise ValueError('反向任务需要同一实际补偿执行器。')
        execution.check();step=execution.step('database')
        if step is None or step['container_id'] is None:
            scene=self.inspector.inspect(execution)
        else:
            from .upgrade_compensation_query import CompensationQueryRecords
            from .upgrade_compensation_attempt import CompensationAttemptRecords
            recovered=(CompensationQueryRecords(self.stop.queue).has_committed_candidate(execution)
                or CompensationAttemptRecords(self.stop.queue).has_committed_candidate(execution))
            phase='after_reverse' if step['result'] is not None or recovered else 'before_reverse'
            scene=self.inspector.inspect(execution,reverse_phase=phase)
            self.stop._peak(execution,scene)
            if step['result'] is not None or recovered:return scene
        parts=native_parts(execution,scene.components,self.inspector.producer,scene.registry)
        if step is not None and step['contract']!=parts.contract:raise InstallConflict('原反向转换意图已变化。')
        if step is None or step['container_id'] is None:
            if parts.job._inspect(parts.job.name) is not None:raise InstallConflict('原反向任务创建结果未知，不能按名称认领或重复创建。')
            self.stop._peak(execution,scene);execution.intent('database',parts.contract)
        grant=parts.admit();ledger=execution.operations.queue.coordinator.capacity
        if step is None or step['container_id'] is None:
            scene=self.stop.stop_original_target(execution)
        def check():parts.check_runtime();ledger.check(grant,parts.registry)
        def before(identity):
            if identity!=execution.step('database')['container_id']:raise InstallConflict('原反向任务CID不同。')
            observed=self.inspector.inspect(execution,reverse_phase='before_reverse')
            self.stop._peak(execution,observed);check()
        if step is not None and step['container_id'] is not None:
            value=parts.job.start_existing(step['container_id'],parts.environment,check_current=check,before_start=before)
        else:
            def created(identity):execution.observe('database',identity);before(identity)
            check();value=parts.job.run(parts.environment,on_created=created)
        check();receipt=parts.job.receipt(value)['transition'];execution.result('database',receipt)
        result=self.inspector.inspect(execution,reverse_phase='after_reverse')
        self.stop._peak(execution,result);check();return result
