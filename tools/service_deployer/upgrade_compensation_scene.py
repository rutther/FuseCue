"""Read the actual unpublished original scene under a real compensation grant.

This is a distinct readonly authority facade, not a fabricated normal recovery
row/execution. Historical completed readonly probes keep their original audit
and capacity owner; missing outcomes are never inferred from an exited child.
No reverse native command, stop/start, publication or capacity write occurs.
"""
from dataclasses import dataclass,field
from types import MappingProxyType
import json

from .application_upgrades import authenticated_upgrade_step
from .application_versions import ApplicationVersion,_digest
from .backup_requests import _encoded,_identity
from .current_deployment import retained_deployment_components
from .local_application import LocalApplication
from .managed_application_upgrade import ManagedApplicationUpgrade
from .retained_upgrades import _InspectionRecords,_inspection_resources,_retirement
from .release import NATIVE_STATE_INSPECTION_CAPABILITY
from .secrets_store import DeploymentSecrets
from .state import InstallConflict
from .upgrade_catalog import parse_approval
from .upgrade_compensation_state import CompensationExecution
from .upgrade_contract import parse_transition
from .upgrade_job import UpgradeJob
from .upgrade_native_inspection import NativeInspectionEvidence,NativeInspectionResource
from .upgrade_recovery import STEPS as ORIGINAL_STEPS
from . import retained_business_inspections as business_queries


@dataclass(frozen=True)
class CompensationOriginalObservation:
    operation_id:str
    grant_id:str
    original_id:str
    head_fingerprint:str
    root_epoch:int
    native_epoch:int
    target_id:str|None
    target_state:str|None
    resources:int
    inspection_ids:tuple
    retained_ids:tuple
    reverse_id:str|None=None
    attempt_ids:tuple=()
    compensated_application_id:str|None=None
    compensated_application_state:str|None=None
    reverse_state:str|None=None


@dataclass(frozen=True)
class CompensationScene:
    observation:CompensationOriginalObservation
    original_receipt:dict=field(repr=False)
    evidence:object=field(repr=False)
    components:object=field(repr=False)
    registry:object=field(repr=False)


class OriginalCompensationEvidence:
    def __init__(self,execution):
        if not isinstance(execution,CompensationExecution):raise ValueError('补偿场景需要真实独立授权。')
        self.execution=execution;self.operations=execution.operations
        self.queue=self.operations.queue;self.permit=execution.permit
        plan=execution.check();value=plan['input']
        self.original=ApplicationVersion(**value['original_version'])
        self._row=MappingProxyType(self.queue._record(plan['original_id']))
        self.approval=parse_approval(self._row['approval_doc'])
        self.transition=parse_transition(_encoded(value['original_transition']))
        self._native_binding=None;self._auxiliary=();self._probe_snapshot=None
        self._business_auxiliary=();self._business_probe_snapshot=None

    @property
    def row(self):return self._row

    def check(self):
        plan=self.execution.check()
        if self.queue._record(plan['original_id'])!=dict(self._row):raise InstallConflict('原升级在补偿观察期间变化。')
        if self._probe_snapshot is not None and _encoded(self._children())!=self._probe_snapshot:
            raise InstallConflict('原生核对日志在补偿观察期间变化。')
        if self._business_probe_snapshot is not None and _encoded(self._business_children())!=self._business_probe_snapshot:
            raise InstallConflict('原业务核对日志或容量在补偿观察期间变化。')
        return dict(self._row)

    def _step(self,db,name):
        plan,_=self.execution._current(db)
        parent=self.queue._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[plan['original_id']]).fetchone())
        row=authenticated_upgrade_step(self.queue,db,parent,name)
        if (name in ('business_close','business_pause') and row is not None and row['result'] is None
                and self._business_probe_snapshot is not None):
            from .upgrade_business_inspection import recorded_business_observation
            observed=recorded_business_observation(self.queue,db,parent,name)
            if observed is not None:
                row={**row,'recovered_result':observed.maintenance,'business_inspection_id':observed.inspection_id}
        return row

    def step(self,name):
        if name not in ORIGINAL_STEPS:raise ValueError('未知原升级步骤。')
        with self.queue.store._write() as db:return self._step(db,name)

    def _children(self):
        with self.queue.store._write() as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='application_upgrade_native_inspection'").fetchone() is None:return []
            rows=db.execute('SELECT * FROM application_upgrade_native_inspection WHERE upgrade_id=? ORDER BY id',[self.row['id']]).fetchall()
            if len(rows)>64:raise InstallConflict('原生核对历史超过有界范围。')
            result=[]
            for row in rows:
                retired=db.execute('SELECT * FROM application_upgrade_native_inspection_retirement WHERE inspection_id=?',[row['id']]).fetchone()
                creator=db.execute('SELECT * FROM application_upgrade_recovery WHERE id=?',[row['id']]).fetchone()
                result.append((dict(row),dict(retired) if retired else None,dict(creator) if creator else None))
        return result

    def candidate_probe_ids(self):
        """Metadata candidates only; load_probes must validate full contracts."""
        parser=_InspectionRecords(self.queue);ids=[];native=self.step('database')
        for raw,retired,_ in self._children():
            row=parser._authenticated(raw);value=row['input'];audit=_retirement(parser,retired,row)
            if (native is None or value['upgrade_id']!=self.row['id'] or value['upgrade_hash']!=self.row['input_hash']
                    or value['original_step_hash']!=native['contract_hash'] or value['original_container_id']!=native['container_id']):
                raise InstallConflict('原生核对候选不属于此原升级。')
            identity=row['container_id'] or (audit or {}).get('observed_container_id')
            if identity is not None:ids.append(identity)
        ids.extend(business_queries.resource_ids(self.queue,self._business_children()))
        if len(ids)!=len(set(ids)):raise InstallConflict('原核对候选CID重复。')
        return tuple(ids)

    def _business_children(self):
        with self.queue.store._write() as db:
            parent=self.queue._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',
                [self.row['id']]).fetchone())
            return business_queries.history_records(self.queue,db,parent)

    def _load_business_probes(self,context):
        self.check();children=self._business_children();snapshot=_encoded(children)
        if not children:
            self._business_probe_snapshot=snapshot;return
        release,runtime=self.queue.catalog.driver(self.approval)
        driver=ManagedApplicationUpgrade._service(context.service,release,runtime)
        saved=DeploymentSecrets(self.queue.store,self.queue.coordinator.key).get('application-upgrade-env:'+self.row['id'])
        if saved is None:raise InstallConflict('原业务观察缺少分离角色环境。')
        states,names=business_queries.inspect_resources(self.queue,children,dict(self.row),driver,self.transition,saved['migration'])
        resources=[]
        for raw,retired,claim in children:
            value=json.loads(raw['document']);identity=raw['container_id'] or (retired or {}).get('observed_container_id')
            if identity is not None:
                resources.append(NativeInspectionResource(value['job_name'],identity,states[identity][0]))
        self._business_auxiliary=tuple(resources);self._business_probe_snapshot=snapshot;self.check()

    def load_probes(self,context):
        self._load_business_probes(context)
        self.check();children=self._children();snapshot=_encoded(children)
        if not children:
            self._probe_snapshot=snapshot;return
        release,runtime=self.queue.catalog.driver(self.approval)
        driver=ManagedApplicationUpgrade._service(context.service,release,runtime)
        saved=DeploymentSecrets(self.queue.store,self.queue.coordinator.key).get('application-upgrade-env:'+self.row['id'])
        if saved is None:raise InstallConflict('原升级环境缺失，不能查回原生核对。')
        native=self.step('database')
        states,_,_= _inspection_resources(self.queue,children,dict(self.row),native,driver,self.transition,saved['migration'])
        parser=_InspectionRecords(self.queue);resources=[];proofs=[]
        state=NATIVE_STATE_INSPECTION_CAPABILITY in release.capabilities
        for raw,retired,_ in children:
            row=parser._authenticated(raw);audit=_retirement(parser,retired,row)
            identity=row['container_id'] or (audit or {}).get('observed_container_id')
            if identity is not None:resources.append(NativeInspectionResource(row['input']['job_name'],identity,states[identity][0]))
            if row['result_doc'] is not None:
                job=UpgradeJob(driver,self.transition,inspect=True,inspection_id=row['id'],**({'inspect_state':True} if state else {}))
                receipt=job.receipt(json.loads(row['result_doc']))
                proof=NativeInspectionEvidence(row['id'],self.row['id'],native['container_id'],identity,
                    row['input']['job_name'],receipt,row['result_auth'])
                if proof.outcome=='committed':proofs.append(proof)
        fingerprints={p.initialization_fingerprint for p in proofs if p.initialization_fingerprint is not None}
        if len(fingerprints)>1:raise InstallConflict('原生核对的初始化身份互相矛盾。')
        self._auxiliary=tuple(resources);self._native_binding=proofs[0] if proofs else None
        self._probe_snapshot=snapshot;self.check()

    def inspection_resources(self):self.check();return (*self._auxiliary,*self._business_auxiliary)

    def native_proof(self):
        self.check()
        if self._native_binding is None:raise InstallConflict('原native结果缺少已完成原生核对凭据。')
        return self._native_binding


class CompensationSceneInspector:
    def __init__(self,queue,resumes,producer):
        from .restore_resume import RestoreResumeRequests
        from .upgrade_backup import UpgradeBackupProducer
        if (not isinstance(resumes,RestoreResumeRequests) or not isinstance(producer,UpgradeBackupProducer)
                or producer.storage is None or resumes.restores.coordinator is not queue.coordinator
                or producer.capacity.coordinator is not queue.coordinator):
            raise ValueError('补偿场景需要同一实际原部署、备份准备器与容量根。')
        self.queue,self.resumes,self.producer=queue,resumes,producer

    def inspect(self,execution,*,reverse_phase=None,query_current=None,query_retiring=None,query_discovery=None,attempt_current=None,
            application_phase=None):
        return self._inspect(execution,reverse_phase=reverse_phase,query_current=query_current,
            query_retiring=query_retiring,query_discovery=query_discovery,attempt_current=attempt_current,application_phase=application_phase)

    def inspect_application_readback(self,execution,*,application_phase):
        if application_phase not in ('awaiting_create','current','after_start'):raise ValueError('只读应用核对不能授权启动。')
        return self._inspect(execution,reverse_phase='after_reverse',application_phase=application_phase,check_space=False)

    def inspect_application_discovery(self,execution,*,candidate_id):
        if not _digest(candidate_id):raise ValueError('应用发现需要有界的候选CID。')
        return self._inspect(execution,reverse_phase='after_reverse',application_phase='discover',
            application_candidate=candidate_id,check_space=False)

    def inspect_attempt_discovery(self,execution,*,attempt_id,candidate_id):
        _identity(attempt_id)
        if not _digest(candidate_id):raise ValueError('写入尝试发现需要准确候选CID。')
        return self._inspect(execution,reverse_phase='pending_reverse',attempt_discovery=(attempt_id,candidate_id),check_space=False)

    def inspect_reverse_discovery(self,execution,*,candidate_id):
        if not _digest(candidate_id):raise ValueError('原反向发现需要明确候选CID。')
        return self._inspect(execution,reverse_phase='discover_reverse',reverse_candidate=candidate_id,check_space=False)

    def inspect_for_child_cleanup(self,execution,*,reverse_phase):
        """Verify finished work without re-admitting a future write peak.

        The returned scene only permits the caller to close that child's own
        metadata reservation. Every subsequent execution uses inspect() again.
        """
        if reverse_phase!='pending_reverse':raise ValueError('子任务收尾需要明确的待核对原生阶段。')
        return self._inspect(execution,reverse_phase=reverse_phase,check_space=False)

    def _inspect(self,execution,*,reverse_phase=None,query_current=None,query_retiring=None,query_discovery=None,
            attempt_current=None,check_space=True,application_phase=None,application_candidate=None,attempt_discovery=None,reverse_candidate=None):
        if not isinstance(execution,CompensationExecution) or execution.operations.queue is not self.queue:
            raise ValueError('补偿场景授权不属于此原升级队列。')
        evidence=OriginalCompensationEvidence(execution)
        reverse=execution.step('database')
        application=execution.step('application')
        if (reverse_phase=='discover_reverse')!=(reverse_candidate is not None):raise ValueError('反向发现候选缺少明确阶段。')
        if reverse_candidate is not None and (application is not None or attempt_discovery is not None
                or any(v is not None for v in (query_current,query_retiring,query_discovery,attempt_current,application_phase))):
            raise InstallConflict('原反向发现必须使用独立只读阶段。')
        if attempt_discovery is not None and (reverse_phase!='pending_reverse' or application_phase is not None
                or any(v is not None for v in (query_current,query_retiring,query_discovery,attempt_current))):
            raise InstallConflict('写入尝试发现必须使用独立只读待查询阶段。')
        if (application_phase=='discover')!=(application_candidate is not None):raise ValueError('应用发现候选没有绑定明确阶段。')
        if application is not None and application_phase is None:
            raise InstallConflict('补偿已进入应用阶段，不能使用仅原生阶段核对器。')
        if application_phase is not None and (application is None or reverse_phase!='after_reverse'
                or any(value is not None for value in (query_current,query_retiring,query_discovery,attempt_current))):
            raise InstallConflict('补偿应用核对需要明确的已提交反向阶段。')
        if reverse_phase is None and reverse is not None and reverse['container_id'] is not None:
            raise InstallConflict('已有反向原生CID，必须指定准确的原生前后阶段核对。')
        if reverse_phase is not None and reverse_phase not in ('before_reverse','after_reverse','pending_reverse','before_attempt','discover_reverse'):
            raise ValueError('未知原生补偿阶段。')
        if (reverse_phase=='before_attempt')!=(attempt_current is not None):raise ValueError('新执行前必须指定原尝试身份。')
        from .upgrade_compensation_query import CompensationQueryRecords
        from .upgrade_compensation_attempt import CompensationAttemptRecords
        queries=CompensationQueryRecords(self.queue);query_ids=queries.ids(execution,query_discovery)
        attempt_ids=CompensationAttemptRecords(self.queue).ids(execution,attempt_discovery)
        steps={name:evidence.step(name) for name in ORIGINAL_STEPS}
        if (any(steps[name] is None for name in ('backup','old_application','database'))
                or steps['backup']['result'] is None or steps['old_application']['result'] is None
                or any(row is not None and row['container_id'] is None for name,row in steps.items() if name!='old_application')):
            raise InstallConflict('原升级步骤或CID未知，必须先核对原结果。')
        extra={}
        if evidence.original.restore_id is None:
            extra={'extra_container_ids':tuple(sorted({row['container_id'] for row in steps.values()
                if row is not None and row['container_id'] is not None}|set(evidence.candidate_probe_ids())
                |set(query_ids)|set(attempt_ids)|({reverse['container_id']} if reverse is not None and reverse['container_id'] is not None else set())
                |({application['container_id']} if application is not None and application['container_id'] is not None else set())
                |({application_candidate} if application_candidate is not None else set())
                |({reverse_candidate} if reverse_candidate is not None else set())))}
        context=retained_deployment_components(self.resumes,self.queue.catalog,evidence.original,permit=execution.permit,**extra)
        registry=self.producer.storage.inspect_retained_compensation(execution,context)
        evidence.load_probes(context)
        original_receipt=steps['database']['result']
        if original_receipt is None:original_receipt=evidence.native_proof().transition_receipt
        if original_receipt is None:raise InstallConflict('原转换尚无已提交原生核对结果。')
        target_state=None
        if steps['new_application'] is not None:
            release,runtime=self.queue.catalog.target(evidence.approval)
            service=ManagedApplicationUpgrade._service(context.service,release,runtime,generation=evidence.row['id'])
            saved=DeploymentSecrets(self.queue.store,self.queue.coordinator.key).get('application-upgrade-env:'+evidence.row['id'])
            if saved is None:raise InstallConflict('原目标环境缺失。')
            actual=LocalApplication(service).inspect(saved['runtime'],allow_created=True)
            if actual is None or actual['Id']!=steps['new_application']['container_id']:raise InstallConflict('原目标CID已变化。')
            target_state=actual['State']['Status']
        from .upgrade_resources import UpgradePhaseResources
        observer=UpgradePhaseResources(evidence,self.resumes,context,self.producer,registry)
        observation=observer.verify_compensation_original(target_state=target_state,reverse_phase=reverse_phase,
            query_current=query_current,query_retiring=query_retiring,query_discovery=query_discovery,
            attempt_current=attempt_current,check_space=check_space,application_phase=application_phase,application_candidate=application_candidate,
            attempt_discovery=attempt_discovery,reverse_candidate=reverse_candidate)
        evidence.check()
        return CompensationScene(observation,dict(original_receipt),evidence,context,registry)
