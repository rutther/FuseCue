"""Fixed original-business observation on the existing readonly child engine.

Separate table/MAC/capacity identity keeps a business result from masquerading
as a native transition. No original step or failure receipt is rewritten.
"""
from dataclasses import dataclass,field
import hashlib
import json
import uuid

from .business_maintenance_job import BusinessMaintenanceJob
from .capacity import CapacityError
from .current_restored_application import RetainedDeploymentComponents
from .managed_application_upgrade import ManagedApplicationUpgrade
from .release import CHANNEL_SWITCH_MAINTENANCE_CAPABILITY
from .secrets_store import DeploymentSecrets
from .state import InstallConflict
from .storage import StorageRegistry
from .upgrade_native_inspection import UpgradeNativeInspection,runtime_root
from .upgrade_recovery import UpgradeRecoveryExecution,UpgradeRecoveryRequests


@dataclass(frozen=True)
class BusinessInspectionEvidence:
    inspection_id:str
    upgrade_id:str
    original_container_id:str
    container_id:str
    job_name:str
    receipt:dict=field(repr=False)
    authentication:str=field(repr=False)

    @property
    def maintenance(self):return self.receipt['maintenance']


@dataclass(frozen=True)
class RecordedBusinessObservation:
    """Authenticated recorded fact, not live resource proof or write authority."""
    inspection_id:str
    creator_id:str
    step:str
    original_container_id:str
    container_id:str
    maintenance:dict=field(repr=False)
    authentication:str=field(repr=False)


def recorded_business_observation(queue,db,parent,step_name):
    """Read a completed source-head observation without filling an old receipt.

    Consumers still need the fixed child's live identity and full phase census.
    A closed observation is not a fabricated 'pause command completed' result.
    """
    from .application_upgrades import authenticated_upgrade_step
    from .application_versions import ApplicationVersion
    from .business_maintenance import parse_business_state
    from .upgrade_catalog import parse_approval
    from .upgrade_contract import ReleaseTransition
    if step_name not in ('business_close','business_pause'):raise ValueError('未知业务回执阶段。')
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='application_upgrade_business_inspection'").fetchone():return None
    parent=queue._authenticated(parent);step=authenticated_upgrade_step(queue,db,parent,step_name)
    if step is None or step['result'] is not None:return None
    history,_=queue.versions._history(db,parent['deployment_id'])
    heads=[h for h in history if h['fingerprint']==parent['expected_head']]
    if len(heads)!=1:raise InstallConflict('原业务观察缺少唯一来源版本。')
    v=ApplicationVersion(**heads[0]['version']);a=parse_approval(parent['approval_doc'])
    transition=ReleaseTransition(parent['id'],v.installation_id,v.business_instance_id,a.from_release,a.to_release,
        v.pg_epoch,v.pg_epoch+1,a.schema_hash,parent['input_hash'],parent['mode'],parent['reverts'])
    parser=object.__new__(UpgradeBusinessInspection);parser.queue=queue
    class CreatorReader:
        _hash=UpgradeRecoveryRequests._hash
        _authenticated=UpgradeRecoveryRequests._authenticated
        def __init__(self):self.queue=queue
    rows=db.execute('SELECT * FROM application_upgrade_business_inspection WHERE upgrade_id=? ORDER BY id',[parent['id']]).fetchall()
    if len(rows)>64:raise InstallConflict('原业务观察数量超过有界上限。')
    result=None
    for raw in rows:
        row=parser._authenticated(raw);value=row['input']
        creator=CreatorReader()._authenticated(db.execute('SELECT * FROM application_upgrade_recovery WHERE id=?',
            [parser._creator_id(row)]).fetchone())
        if (value['upgrade_hash']!=parent['input_hash'] or creator['upgrade_id']!=parent['id']
                or value['recovery_hash']!=creator['input_hash'] or value['recovery_epoch']>creator['epoch']
                or creator['expected_head']!=parent['expected_head']
                or value['transition_hash']!=hashlib.sha256(transition.document()).hexdigest()
                or value['image_id']!=(a.to_image if a.mode=='upgrade' else a.from_image)
                or value['job_name']!='siteos-cv-job-'+hashlib.sha256((transition.request_id+':business_inspect:'+row['id']).encode()).hexdigest()[:24]):
            raise InstallConflict('原业务观察未绑定相同转换及新授权。')
        if value['original_step_hash']!=step['contract_hash']:continue
        if value['original_container_id']!=step['container_id']:raise InstallConflict('原业务观察对应另一CID。')
        retirement=parser._retirement(db,row)
        if row['result_doc'] is None:continue
        if row['completion_auth'] is None:
            if retirement is None:continue
            if (retirement.get('kind')!='inactive_readonly' or retirement.get('native_receipt_verified') is not True
                    or retirement.get('observed_container_id')!=row['container_id']):
                raise InstallConflict('原业务查回没有保留有效结果的精确处置证明。')
        ledger=queue.coordinator.capacity
        if ledger is None:raise InstallConflict('原业务观察缺少主机容量凭据。')
        with ledger._read() as capacity:
            ledger._metadata(capacity)
            claim=capacity.execute('SELECT * FROM capacity_claim WHERE operation_id=?',[row['id']]).fetchone()
        if (claim is None or claim['state']!='finished' or claim['cursor']!=4
                or claim['instance_id']!=parent['deployment_id'] or claim['epoch']!=value['recovery_epoch']
                or json.loads(claim['plan'])!=value['plan']
                or hashlib.sha256(claim['plan'].encode()).hexdigest()!=claim['fingerprint']):
            raise InstallConflict('原业务观察自己的容量尚未认证结束。')
        receipt=json.loads(row['result_doc'])
        if not isinstance(receipt,dict) or set(receipt)!={'maintenance'}:raise InstallConflict('原业务观察回执格式不同。')
        maintenance=parse_business_state(transition,receipt['maintenance'],action='inspect')
        if (maintenance['release_digest'],maintenance['epoch'])!=(transition.from_release,transition.from_epoch):
            raise InstallConflict('原业务观察不是切换前的native代次。')
        if maintenance['state']!='closed':continue
        observed=RecordedBusinessObservation(row['id'],creator['id'],step_name,step['container_id'],row['container_id'],
            maintenance,row['result_auth'])
        if result is not None and result.maintenance!=observed.maintenance:
            raise InstallConflict('多个原业务观察给出矛盾的渠道快照。')
        result=observed
    return result


class UpgradeBusinessInspection(UpgradeNativeInspection):
    TABLE='application_upgrade_business_inspection'
    RETIREMENT='application_upgrade_business_inspection_retirement'

    def _mac(self,purpose,value):return self.queue._mac(b'upgrade-business-inspection-'+purpose+b'-v1\0',value)

    def _runtime_root(self,driver):return runtime_root(driver)

    def _identity(self,execution):
        return str(uuid.uuid5(uuid.UUID(execution.row['id']),'siteos.original-business-inspection.v1'))

    def _creator_id(self,row):return row['input']['authorizing_recovery_id']

    def _input(self,value,execution):
        return {**value,'authorizing_recovery_id':execution.row['id']}

    def _authenticated(self,raw):
        row=super()._authenticated(raw)
        try:
            creator=row['input']['authorizing_recovery_id']
            if (str(uuid.UUID(creator))!=creator or row['id']!=str(uuid.uuid5(uuid.UUID(creator),
                    'siteos.original-business-inspection.v1'))):raise ValueError()
        except (ValueError,KeyError,TypeError):raise InstallConflict('原业务核对缺少精确的新授权身份。') from None
        return row

    def _original_step(self,execution):
        for action in ('close','pause'):
            row=execution.step('business_'+action)
            if row is not None and row['result'] is None:return row
        raise InstallConflict('原业务关闭或排空不缺少回执，不能重复核对。')

    def resource_ids(self,execution):
        if not isinstance(execution,UpgradeRecoveryExecution) or execution.requests.queue is not self.queue:
            raise ValueError('业务核对资源清单需要同一原恢复授权。')
        parent=execution.check()
        with self.store._write() as db:
            if not db.execute(f'SELECT 1 FROM {self.TABLE} WHERE upgrade_id=?',[parent['id']]).fetchone():return ()
        return super().resource_ids(execution)

    def _parts(self,execution,context,registry):
        self._require_root()
        if (not isinstance(execution,UpgradeRecoveryExecution) or execution.requests.queue is not self.queue
                or not isinstance(context,RetainedDeploymentComponents) or not isinstance(registry,StorageRegistry)
                or registry.roots.get('control')!=self.store.root or registry.roots.get('ledger')!=self.ledger.root):
            raise ValueError('原业务核对需要同一恢复授权、上下文及计费根。')
        parent=execution.check();old=execution.original
        if context.version!=old or registry.target_instance!=old.deployment_id:
            raise InstallConflict('原业务核对不属于当前部署。')
        step=self._original_step(execution)
        if step['container_id'] is None:raise InstallConflict('原业务CID缺失，须先核对原创建结果。')
        transition=execution.transition;release,runtime=self.queue.catalog.driver(execution.approval)
        if CHANNEL_SWITCH_MAINTENANCE_CAPABILITY not in release.capabilities:
            raise InstallConflict('批准驱动缺少业务维护只读能力。')
        driver=ManagedApplicationUpgrade._service(context.service,release,runtime)
        driver._validate_image();driver._validate_network()
        saved=DeploymentSecrets(self.store,self.queue.coordinator.key).get('application-upgrade-env:'+parent['id'])
        expected={'runtime':{**context.environments['runtime'],'CONVERSATIONS_RELEASE_DIGEST':execution.approval.to_release},
            'migration':{**context.environments['migration'],'CONVERSATIONS_RELEASE_DIGEST':release.digest}}
        if saved!=expected:raise InstallConflict('原业务私有环境或分离角色变化。')
        action=step['contract'].get('action')
        if action not in ('close','pause'):raise InstallConflict('原业务动作不是固定关闭或排空。')
        original=BusinessMaintenanceJob(driver,transition,action=action);original.environment=dict(saved['migration'])
        actual=original.inspected_terminal()
        if (actual['Id']!=step['container_id'] or actual['State']['Status']!='exited' or actual['State']['Running'] is not False
                or step['contract']!={'name':original.name,'image_id':driver.image,'action':action,
                    'transition_hash':hashlib.sha256(transition.document()).hexdigest()}):
            raise InstallConflict('原业务任务仍在执行或固定合同/CID不符。')
        device=runtime_root(driver)
        if (set(device)!={'path','device','inode','mount_id'} or type(device['device']) is not int
                or device['device']!=registry.discover('control').device):
            raise CapacityError('业务核对子任务的Docker元数据盘未计入控制预算。')
        execution.check()
        return parent,step,transition,driver,saved['migration'],device

    def run(self,execution,context,registry):
        execution.check()
        if execution.step('database') is not None or execution.step('new_application') is not None:
            raise InstallConflict('新业务查询只允许native切换前；已有观察仍可单独核对。')
        return super().run(execution,context,registry)

    def _job(self,driver,transition,environment,identity):
        job=BusinessMaintenanceJob(driver,transition,action='inspect',inspection_id=identity)
        job.environment=dict(environment)
        original=job.receipt
        def receipt(value):
            result=original(value);state=result['maintenance']
            if (state['release_digest'],state['epoch'])!=(transition.from_release,transition.from_epoch):
                raise InstallConflict('原业务只读回执不是尚未切换的原native版本。')
            return result
        job.receipt=receipt
        return job

    def _evidence(self,row,receipt):
        return BusinessInspectionEvidence(row['id'],row['upgrade_id'],row['input']['original_container_id'],
            row['container_id'],row['input']['job_name'],receipt,row['result_auth'])
