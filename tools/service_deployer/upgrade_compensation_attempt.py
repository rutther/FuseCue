"""Explicit apply attempts after a signed, newer not-committed observation.

Logical transition and original CID/stdout remain immutable. A separate grant,
input, child identity, result writer and capacity record describe each attempt.
Unknown children never authorize automatic recreation or another write attempt.
"""
from dataclasses import dataclass,field
import hashlib,hmac,json

from .backup_requests import _encoded,_identity
from .application_versions import _digest
from .capacity import CapacityError,PHASES
from .restore_completion import _application_snapshot,verify_transition_application_state
from .state import InstallConflict
from .transition_state import parse_transition_state
from .upgrade_compensation_native import native_parts,require_root
from .upgrade_compensation_query import CompensationQueryRecords
from .upgrade_job import UpgradeJob
from .upgrade_native_inspection import UpgradeNativeInspection


@dataclass(frozen=True)
class NativeAttemptResource:
    name:str
    container_id:str
    status:str


@dataclass(frozen=True)
class CompensationAttemptEvidence:
    attempt_id:str
    upgrade_id:str
    original_container_id:str
    container_id:str
    receipt:dict=field(repr=False)
    authentication:str=field(repr=False)

    @property
    def source_kind(self):return 'apply_attempt'
    @property
    def outcome(self):return 'committed'
    @property
    def transition_receipt(self):return self.receipt['transition']
    @property
    def initialization_fingerprint(self):return None


class CompensationAttemptRecords(CompensationQueryRecords):
    TABLE='upgrade_compensation_native_attempt'
    DOMAIN=b'compensation-native-attempt-'
    INPUT_FIELDS=CompensationQueryRecords.INPUT_FIELDS|{'precondition'}
    RETIREMENT_KINDS=frozenset()

    def __init__(self,queue):
        # Initialize the shared readonly journal before opening an attempt
        # transaction; a nested schema constructor would lock the same SQLite.
        self.queries=CompensationQueryRecords(queue);super().__init__(queue)

    def _specific_input(self,db,execution,plan,row,value,creator):
        ref=value['precondition']
        if not isinstance(ref,dict) or set(ref)!={'query_id','input_auth','result_auth','root_epoch'}:
            raise InstallConflict('执行尝试没有明确的未提交查询来源。')
        query=self.queries._record(db,execution,db.execute('SELECT * FROM '+self.queries.TABLE+' WHERE id=?',[ref['query_id']]).fetchone())
        if (ref!={'query_id':query['id'],'input_auth':query['authentication'],'result_auth':query['result_auth'],
                    'root_epoch':query['input']['root_epoch']}
                or query['result_doc'] is None or query['completion_doc'] is None and query['retirement_doc'] is None
                or query['input']['root_epoch']>=creator['root_epoch']):
            raise InstallConflict('重试必须由查询之后的新授权发起。')
        decoded=json.loads(query['result_doc'])
        if (decoded.get('action')!='inspect-state' or parse_transition_state(execution.operations._transition(plan),
                decoded['observation'])['outcome']!='not_committed'):
            raise InstallConflict('没有明确未提交的原生状态凭据，未执行重试。')
        original=execution.operations._steps(db,plan)['database']
        original_creator=execution.operations._grant(db,original['input']['grant_id'])
        if query['input']['root_epoch']<=original_creator['root_epoch']:
            raise InstallConflict('未提交查询早于原转换执行授权。')
        others=db.execute('SELECT id,document,authentication FROM '+self.TABLE+' WHERE operation_id=? AND id<>?',[plan['id'],row['id']]).fetchall()
        if len(others)>63:raise InstallConflict('原生执行尝试超过有界数量。')
        for other in others:
            if not hmac.compare_digest(other['authentication'],self._mac(b'input',{'document':other['document']})):
                raise InstallConflict('原执行尝试历史无法认证。')
            old=json.loads(other['document']);writer=execution.operations._grant(db,other['id'])
            if (old['operation_auth']!=plan['authentication'] or old['grant_auth']!=writer['authentication']
                    or old['root_epoch']!=writer['root_epoch']):raise InstallConflict('原执行尝试授权不同。')
            if old['root_epoch']<creator['root_epoch'] and old['root_epoch']>=query['input']['root_epoch']:
                raise InstallConflict('未提交查询早于另一次执行尝试，必须重新核对。')

    def _specific_record(self,db,execution,plan,row,creator):
        if row['result_doc'] is None:return
        value=json.loads(row['result_doc'])
        if not isinstance(value,dict) or set(value)!={'receipt','writer_grant','writer_auth'}:
            raise InstallConflict('执行尝试结果没有准确的实际写入者。')
        writer=execution.operations._grant(db,value['writer_grant'])
        if (writer['authentication']!=value['writer_auth'] or writer['operation_id']!=plan['id']
                or writer['input']['operation_auth']!=plan['authentication'] or writer['root_epoch'] is None
                or writer['root_epoch']<creator['root_epoch']):raise InstallConflict('执行尝试结果属于另一授权。')

    def ids(self,execution,discovery=None):
        if discovery is not None:
            if not isinstance(discovery,tuple) or len(discovery)!=2 or not _digest(discovery[1]):raise ValueError('执行尝试发现需要独立准确候选。')
            _identity(discovery[0])
        result=[];found=discovery is None
        for row in self.rows(execution):
            identity=row['container_id']
            if discovery is not None and row['id']==discovery[0]:
                if identity is not None or row['result_doc'] is not None:raise InstallConflict('发现不能覆盖原尝试观察。')
                identity=discovery[1];found=True
            if identity is not None:result.append(identity)
        if not found:raise InstallConflict('原执行尝试发现不属于此操作。')
        if len(set(result))!=len(result):raise InstallConflict('执行尝试CID重复。')
        return tuple(result)

    def _observation_auth(self,db,execution,plan,row):
        from .compensation_attempt_discovery import attempt_observation_auth
        return attempt_observation_auth(self,db,execution,plan,row,super()._observation_auth(db,execution,plan,row))

    def _parts(self,execution,context,producer,registry,row):
        parts=native_parts(execution,context,producer,registry)
        job=UpgradeJob(parts.job.service,execution.transition,attempt_id=row['id']);job.environment=dict(parts.environment)
        value=row['input']
        if (value['job_name']!=job.name or value['image_id']!=parts.job.service.image
                or value['environment_hash']!=parts.contract['environment_hash'] or value['capacity']!=parts.contract['capacity']):
            raise InstallConflict('原执行尝试不属于同一镜像/环境/物理预算。')
        return parts,job

    def _token(self,row,grant):return self._mac(b'capacity-token',{'input':row['authentication'],'grant':grant['authentication']})

    def _claim(self,row,parts):
        e=parts.execution;ledger=self.queue.coordinator.capacity
        with self.store._write() as db:
            plan,current=e._current(db)
            grants=[e.operations._grant(db,r[0]) for r in db.execute('SELECT id FROM upgrade_compensation_grant WHERE operation_id=?',[plan['id']])]
        with ledger._write() as db:
            ledger._metadata(db);raw=db.execute('SELECT * FROM capacity_claim WHERE operation_id=?',[row['id']]).fetchone()
            if raw is None:return None
            claim=dict(raw);owners=[g for g in grants if g['root_epoch']==claim['epoch']
                and g['input']['operation_auth']==row['input']['operation_auth']
                and claim['token_hash']==hashlib.sha256(self._token(row,g).encode()).hexdigest()]
            if (claim['instance_id']!=parts.registry.target_instance or claim['epoch']<row['input']['root_epoch']
                    or claim['epoch']>current['root_epoch'] or len(owners)!=1
                    or json.loads(claim['plan'])!=row['input']['capacity']['plan']
                    or hashlib.sha256(claim['plan'].encode()).hexdigest()!=claim['fingerprint']):
                raise CapacityError('执行尝试预留不属于原授权链或预算。')
            ledger._samples(json.loads(claim['plan']),parts.registry)
        return claim

    def admit(self,execution,row,parts):
        claim=self._claim(row,parts)
        if claim is None and row['container_id'] is not None:raise CapacityError('已创建执行尝试缺少原预算。')
        if claim is not None and (claim['state']!='active' or claim['cursor']!=0):raise CapacityError('原执行尝试的预算已结束。')
        with self.store._write() as db:_,grant=execution._current(db)
        parts.check_runtime();execution.check()
        return self.queue.coordinator.capacity.reserve(parts.registry,row['id'],grant['root_epoch'],
            self._token(row,grant),row['input']['capacity']['budget'])

    def resources(self,execution,context,producer,registry,*,current=None,discovery=None):
        if discovery is not None and current is not None:raise ValueError('发现不能同时授权启动。')
        self.ids(execution,discovery)
        discovered=discovery is None
        resources=[];proofs=[];found=current is None
        for row in self.rows(execution):
            parts,job=self._parts(execution,context,producer,registry,row);claim=self._claim(row,parts)
            if discovery is not None and row['id']==discovery[0]:
                if row['container_id'] is not None or row['result_doc'] is not None or claim is None or claim['state']!='active' or claim['cursor']!=0:
                    raise InstallConflict('原写入尝试缺少准确NULL观察或原持有预算。')
                actual=UpgradeNativeInspection._inactive(job)
                if actual['Id']!=discovery[1] or (actual['State']['Status']=='created' and type(actual.get('RestartCount')) is not int):
                    raise InstallConflict('写入候选不是准确CID或原从未启动状态。')
                resources.append(NativeAttemptResource(job.name,actual['Id'],actual['State']['Status']));discovered=True
                continue
            if row['container_id'] is None:
                if job._inspect(job.name) is not None or row['result_doc'] is not None:
                    raise InstallConflict('执行尝试创建结果未知，未按名称认领或重建。')
                continue
            if claim is None:raise CapacityError('已创建执行尝试缺少原预留。')
            actual=UpgradeNativeInspection._inactive(job)
            if actual['Id']!=row['container_id']:raise InstallConflict('执行尝试精确CID不同。')
            if current==row['id']:
                if actual['State']['Status']!='created' or row['result_doc'] is not None:
                    raise InstallConflict('原尝试不是尚未启动的准确子任务。')
                found=True
            resources.append(NativeAttemptResource(job.name,row['container_id'],actual['State']['Status']))
            if row['result_doc'] is not None:
                actual=job.inspected()
                if actual['Id']!=row['container_id']:raise InstallConflict('执行尝试完成CID不同。')
                receipt=job.receipt(json.loads(row['result_doc'])['receipt'])
                if row['completion_doc'] is not None:
                    if claim['state']!='finished' or claim['cursor']!=len(PHASES):raise CapacityError('执行尝试自己的收尾未完成。')
                    proofs.append(CompensationAttemptEvidence(row['id'],row['operation_id'],row['input']['original_container_id'],
                        row['container_id'],receipt,row['result_auth']))
        if not found or not discovered:raise InstallConflict('核对没有找到原尝试的精确CID。')
        execution.check();return tuple(resources),tuple(proofs)

    def has_committed_candidate(self,execution):
        return any(row['result_doc'] is not None and row['completion_doc'] is not None for row in self.rows(execution))

    def save_result(self,execution,identity,receipt):
        with self.store._write() as db:
            plan,grant=execution._current(db);row=self._record(db,execution,db.execute('SELECT * FROM '+self.TABLE+' WHERE id=?',[identity]).fetchone())
            if row['container_id'] is None:raise InstallConflict('执行尝试CID缺失。')
            value={'receipt':receipt,'writer_grant':grant['id'],'writer_auth':grant['authentication']};doc=_encoded(value).decode()
            if row['result_doc'] is not None:
                if json.loads(row['result_doc'])['receipt']!=receipt:raise InstallConflict('执行尝试原结果不能替换。')
                return
            db.execute('UPDATE '+self.TABLE+' SET result_doc=?,result_auth=? WHERE id=?',
                [doc,self._mac(b'result',{'input':row['authentication'],'container_id':row['container_id'],'document':doc}),identity])


class CompensationAttemptDriver:
    def __init__(self,native_driver):
        from .upgrade_compensation_native import CompensationNativeDriver
        if not isinstance(native_driver,CompensationNativeDriver):raise ValueError('执行尝试需要实际反向执行器。')
        self.native=native_driver;self.inspector=native_driver.inspector;self.records=CompensationAttemptRecords(native_driver.stop.queue)

    def _finish(self,execution,row,scene,parts,job,receipt):
        receipt=job.receipt(receipt);actual=job.inspected()
        if actual['Id']!=row['container_id']:raise InstallConflict('执行尝试完成CID不同。')
        execution.check();parts.check_runtime()
        sample=_application_snapshot(scene.components.database,scene.components.database_id,scene.components.values,native=True)
        verify_transition_application_state(scene.components.database,scene.components.database_id,scene.components.values,
            execution.transition,scene.components.paths['media'],sample.get('initialization_fingerprint'),side='after',quiescent=True,
            **({'allow_uninitialized_media':True} if scene.components.version.restore_id is None else {}))
        self.records.save_result(execution,row['id'],receipt)
        row=self.records.record(execution,row['id']);claim=self.records._claim(row,parts)
        if claim is None:raise CapacityError('执行尝试原预留丢失，未释放其他任务。')
        self.records.queue.coordinator.capacity.complete_verified(parts.registry,row['id'],claim['epoch'],
            row['input']['capacity']['budget'],check_current=execution.check)
        self.records.audit(execution,row,'completion',{'result_auth':row['result_auth']})
        return self.native.apply(execution)

    def retry(self,execution,*,confirmation):
        require_root()
        if confirmation!='RETRY PROVEN UNCOMMITTED REVERSE':raise ValueError('必须明确确认未提交后的独立执行尝试。')
        rows=self.records.rows(execution)
        if self.records.has_committed_candidate(execution) or self.records.queries.has_committed_candidate(execution):
            return self.native.apply(execution)
        incomplete=[r for r in rows if r['result_doc'] is not None and r['completion_doc'] is None]
        if incomplete:
            if len(incomplete)!=1:raise InstallConflict('多个执行尝试的完成状态需要分别核对。')
            scene=self.inspector.inspect_for_child_cleanup(execution,reverse_phase='pending_reverse')
            row=incomplete[0];parts,job=self.records._parts(execution,scene.components,self.inspector.producer,scene.registry,row)
            return self._finish(execution,row,scene,parts,job,json.loads(row['result_doc'])['receipt'])
        scene=self.inspector.inspect(execution,reverse_phase='pending_reverse');self.native.stop._peak(execution,scene)
        parts=native_parts(execution,scene.components,self.inspector.producer,scene.registry)
        _,proofs=self.records.queries.resources(execution,scene.components,self.inspector.producer,scene.registry)
        candidates=[]
        for proof in proofs:
            if proof.outcome=='not_committed':candidates.append(self.records.queries.record(execution,proof.inspection_id))
        if not candidates:raise InstallConflict('没有准确的未提交原生查询，未创建执行尝试。')
        query=max(candidates,key=lambda r:r['input']['root_epoch'])
        created=[]
        for row in rows:
            previous_parts,job=self.records._parts(execution,scene.components,self.inspector.producer,scene.registry,row)
            if row['container_id'] is None:
                raise InstallConflict('原执行尝试意图尚无明确创建结果，须先发现或无执行收口。')
            if UpgradeNativeInspection._inactive(job)['State']['Status']=='created':created.append(row)
            else:
                claim=self.records._claim(row,previous_parts)
                if claim is None or claim['epoch']>=query['input']['root_epoch']:
                    raise InstallConflict('未提交查询早于原尝试的最近执行授权，必须重新查回。')
        if len(created)>1:raise InstallConflict('有多个未启动执行尝试，不选择性忽略。')
        if created:row=created[0]
        else:
            if len(rows)>=64 or query['input']['root_epoch']>=execution.row['root_epoch']:
                raise InstallConflict('需要查询之后的新授权，且执行历史必须有界。')
            identity=execution.row['id']
            if any(r['id']==identity for r in self.records.queries.rows(execution)):
                raise InstallConflict('同一授权已经用于查询，不能再冒充新的写入尝试。')
            job=UpgradeJob(parts.job.service,execution.transition,attempt_id=identity);job.environment=dict(parts.environment)
            if job._inspect(job.name) is not None:raise InstallConflict('新执行尝试名称已有未知资源。')
            with self.records.store._write() as db:
                plan,grant=execution._current(db);step=execution.operations._steps(db,plan)['database']
                value={'schema_version':1,'id':identity,'operation_id':plan['id'],'operation_auth':plan['authentication'],
                    'grant_auth':grant['authentication'],'root_epoch':grant['root_epoch'],'native_auth':step['authentication'],
                    'original_container_id':step['container_id'],'transition_hash':parts.contract['transition_hash'],
                    'job_name':job.name,'image_id':parts.job.service.image,'environment_hash':parts.contract['environment_hash'],
                    'capacity':parts.contract['capacity'],'precondition':{'query_id':query['id'],'input_auth':query['authentication'],
                        'result_auth':query['result_auth'],'root_epoch':query['input']['root_epoch']}}
                doc=_encoded(value).decode()
                db.execute('INSERT INTO '+self.records.TABLE+'(id,operation_id,document,authentication) VALUES(?,?,?,?)',
                    [identity,plan['id'],doc,self.records._mac(b'input',{'document':doc})])
                # Reject before commit so an invalid/stale intent never makes
                # the immutable journal unreadable for subsequent recovery.
                self.records._record(db,execution,db.execute('SELECT * FROM '+self.records.TABLE+' WHERE id=?',[identity]).fetchone())
            row=self.records.record(execution,identity)
        parts,job=self.records._parts(execution,scene.components,self.inspector.producer,scene.registry,row)
        parts.admit();grant=self.records.admit(execution,row,parts);ledger=self.records.queue.coordinator.capacity
        def current():execution.check();parts.check_runtime();ledger.check(grant,parts.registry)
        def before(identity):
            if identity!=self.records.record(execution,row['id'])['container_id']:raise InstallConflict('原执行尝试CID不同。')
            observed=self.inspector.inspect(execution,reverse_phase='before_attempt',attempt_current=row['id'])
            self.native.stop._peak(execution,observed);current()
        if row['container_id'] is None:
            def observed(identity):self.records.observe(execution,row['id'],identity);before(identity)
            current();result=job.run(parts.environment,on_created=observed)
        else:result=job.start_existing(row['container_id'],parts.environment,check_current=current,before_start=before)
        row=self.records.record(execution,row['id'])
        return self._finish(execution,row,scene,parts,job,result)
