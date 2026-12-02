"""Bounded, separately journaled readonly queries for an uncertain reverse.

Each query belongs to a real compensation grant, never a fabricated normal
recovery. Unknown readonly children are retained; a fresh grant can explicitly
disposition an inactive child, including a separately audited CID discovery.
Neither the original missing stdout nor the reverse apply CID is rewritten.
"""
from dataclasses import dataclass
import hashlib,hmac,json,re

from .application_versions import _digest
from .backup_requests import _encoded,_identity
from .capacity import CapacityError,PHASES
from .docker_control import DockerControl
from .release import NATIVE_STATE_INSPECTION_CAPABILITY
from .restore_completion import _application_snapshot,verify_transition_application_state
from .state import InstallConflict
from .transition_state import parse_transition_state
from .upgrade_compensation_state import CompensationExecution
from .upgrade_job import UpgradeJob
from .upgrade_native_inspection import NativeInspectionEvidence,NativeInspectionResource,UpgradeNativeInspection


@dataclass(frozen=True)
class CompensationQueryDiscovery:
    operation_id:str
    query_id:str
    grant_id:str
    container_id:str


def discover_candidate(name):
    """A name locates an untrusted candidate only; full job proof follows."""
    if not isinstance(name,str) or re.fullmatch('siteos-cv-job-[a-f0-9]{24}',name) is None:
        raise ValueError('未知只读查询名称。')
    actual=DockerControl()._inspect(name)
    if actual is None:return None
    if not _digest(actual.get('Id')):raise InstallConflict('只读查询候选CID未知。')
    return actual['Id']


class CompensationQueryRecords:
    TABLE='upgrade_compensation_native_query'
    DOMAIN=b'compensation-native-query-'
    INPUT_FIELDS={'schema_version','id','operation_id','operation_auth','grant_auth','root_epoch',
        'native_auth','original_container_id','transition_hash','job_name','image_id','environment_hash','capacity'}
    RETIREMENT_KINDS=frozenset(('inactive_readonly','not_started_no_child'))

    def __init__(self,queue):
        if self.TABLE not in ('upgrade_compensation_native_query','upgrade_compensation_native_attempt'):
            raise ValueError('未知原生子任务日志类型。')
        self.queue,self.store=queue,queue.store
        with self.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS '''+self.TABLE+'''(
                id TEXT PRIMARY KEY,operation_id TEXT NOT NULL,document TEXT NOT NULL,authentication TEXT NOT NULL,
                container_id TEXT,observation_auth TEXT,result_doc TEXT,result_auth TEXT,
                completion_doc TEXT,completion_auth TEXT,retirement_doc TEXT,retirement_auth TEXT)''')

    def _mac(self,purpose,value):return self.queue._mac(self.DOMAIN+purpose+b'-v1\0',value)

    def _specific_input(self,db,execution,plan,row,value,creator):pass

    def _specific_record(self,db,execution,plan,row,creator):pass

    def _observation_auth(self,db,execution,plan,row):
        if row['container_id'] is None:return None
        return self._mac(b'cid',{'input':row['authentication'],'container_id':row['container_id']})

    def _record(self,db,execution,raw):
        if raw is None:raise InstallConflict('原补偿只读查询记录不存在。')
        row=dict(raw);plan,_=execution._current(db);doc=row['document']
        if (not isinstance(doc,str) or len(doc.encode())>65536 or not hmac.compare_digest(
                row['authentication'],self._mac(b'input',{'document':doc}))):raise InstallConflict('原只读查询意图无法认证。')
        value=json.loads(doc);fields=self.INPUT_FIELDS
        creator=execution.operations._grant(db,row['id']);step=execution.operations._steps(db,plan).get('database')
        if (not isinstance(value,dict) or set(value)!=fields or _encoded(value).decode()!=doc
                or type(value['schema_version']) is not int or value['schema_version']!=1
                or value['id']!=row['id'] or value['operation_id']!=row['operation_id'] or row['operation_id']!=plan['id']
                or row['id']==plan['id'] or value['operation_auth']!=plan['authentication']
                or creator['operation_id']!=plan['id'] or creator['input']['operation_auth']!=plan['authentication']
                or creator['authentication']!=value['grant_auth'] or creator['root_epoch']!=value['root_epoch']
                or step is None or value['native_auth']!=step['authentication'] or step['container_id']!=value['original_container_id']
                or value['transition_hash']!=hashlib.sha256(execution.operations._transition(plan).document()).hexdigest()):
            raise InstallConflict('只读查询不属于此原补偿native合同或真实授权。')
        self._specific_input(db,execution,plan,row,value,creator)
        observation=self._observation_auth(db,execution,plan,row)
        if row['container_id'] is not None:
            if not _digest(row['container_id']) or not hmac.compare_digest(row['observation_auth'] or '',
                    observation):
                raise InstallConflict('只读查询原CID观察无法认证。')
        elif row['observation_auth'] is not None or observation is not None:raise InstallConflict('只读查询CID观察不完整。')
        if row['result_doc'] is not None:
            if row['container_id'] is None or not hmac.compare_digest(row['result_auth'] or '',self._mac(b'result',{
                    'input':row['authentication'],'container_id':row['container_id'],'document':row['result_doc']})):
                raise InstallConflict('只读查询原结果无法认证。')
        elif row['result_auth'] is not None:raise InstallConflict('只读查询结果不完整。')
        for kind in ('completion','retirement'):
            body=row[kind+'_doc'];auth=row[kind+'_auth']
            if body is None:
                if auth is not None:raise InstallConflict('只读查询收尾审计不完整。')
                continue
            if not isinstance(body,str) or len(body.encode())>8192 or not hmac.compare_digest(auth or '',self._mac(kind.encode(),{'document':body})):
                raise InstallConflict('只读查询收尾审计无法认证。')
            audit=json.loads(body);writer=execution.operations._grant(db,audit['grant_id'])
            expected={'query_id','query_auth','grant_id','grant_auth'}|({'result_auth'} if kind=='completion' else {'observed_container_id','kind'})
            if (set(audit)!=expected or audit['query_id']!=row['id'] or audit['query_auth']!=row['authentication']
                    or writer['authentication']!=audit['grant_auth'] or writer['operation_id']!=plan['id']
                    or writer['input']['operation_auth']!=plan['authentication']
                    or kind=='completion' and (row['result_auth'] is None or audit['result_auth']!=row['result_auth'])
                    or kind=='retirement' and (writer['id']==creator['id'] or writer['root_epoch']<=creator['root_epoch']
                    or audit['kind'] not in self.RETIREMENT_KINDS
                        or audit['kind']=='not_started_no_child' and (audit['observed_container_id'] is not None
                            or row['container_id'] is not None or row['result_doc'] is not None)
                        or audit['kind']=='inactive_readonly' and (not _digest(audit['observed_container_id'])
                            or row['container_id'] is not None and audit['observed_container_id']!=row['container_id']))):
                raise InstallConflict('只读查询审计引用了另一合同或原授权。')
        self._specific_record(db,execution,plan,row,creator)
        return {**row,'input':value}

    def rows(self,execution):
        if not isinstance(execution,CompensationExecution) or execution.operations.queue is not self.queue:
            raise ValueError('只读查询需要同一原补偿执行身份。')
        with self.store._write() as db:
            plan,_=execution._current(db)
            raw=db.execute('SELECT * FROM '+self.TABLE+' WHERE operation_id=? ORDER BY id',[plan['id']]).fetchall()
            if len(raw)>64:raise InstallConflict('原补偿只读查询超过有界数量。')
            return tuple(self._record(db,execution,row) for row in raw)

    def record(self,execution,identity):
        _identity(identity)
        with self.store._write() as db:return self._record(db,execution,db.execute(
            'SELECT * FROM '+self.TABLE+' WHERE id=?',[identity]).fetchone())

    def ids(self,execution,discovery=None):
        if discovery is not None and not isinstance(discovery,CompensationQueryDiscovery):raise ValueError('发现候选需要明确的原查询身份。')
        rows=self.rows(execution);result=[];found=False
        for row in rows:
            retired=json.loads(row['retirement_doc']) if row['retirement_doc'] else None
            identity=row['container_id'] or (retired or {}).get('observed_container_id')
            if discovery is not None and discovery.query_id==row['id']:
                if (not isinstance(discovery,CompensationQueryDiscovery) or discovery.operation_id!=row['operation_id']
                        or discovery.grant_id!=execution.row['id'] or identity is not None or not _digest(discovery.container_id)):
                    raise ValueError('原查询发现候选不属于此新授权。')
                identity=discovery.container_id;found=True
            if identity is not None:result.append(identity)
        if discovery is not None and not found:raise ValueError('原查询发现候选没有原意图。')
        if len(set(result))!=len(result):raise InstallConflict('原查询CID在多个记录间重复。')
        return tuple(result)

    def _parts(self,execution,context,producer,registry,row):
        from .upgrade_compensation_native import native_parts
        parts=native_parts(execution,context,producer,registry);value=row['input']
        state=NATIVE_STATE_INSPECTION_CAPABILITY in parts.job.service.release.capabilities
        job=UpgradeJob(parts.job.service,execution.transition,inspect=True,inspection_id=row['id'],inspect_state=state)
        job.environment=dict(parts.environment)
        if (value['job_name']!=job.name or value['image_id']!=parts.job.service.image
                or value['environment_hash']!=parts.contract['environment_hash'] or value['capacity']!=parts.contract['capacity']):
            raise InstallConflict('原查询镜像/环境/物理预算合同不同。')
        return parts,job

    def _claim(self,row,parts):
        ledger=self.queue.coordinator.capacity;value=row['input'];token=self._mac(b'capacity-token',{'input':row['authentication']})
        with ledger._write() as db:
            ledger._metadata(db);raw=db.execute('SELECT * FROM capacity_claim WHERE operation_id=?',[row['id']]).fetchone()
            if raw is None:return None
            claim=dict(raw)
            if (claim['instance_id']!=parts.registry.target_instance or claim['epoch']!=value['root_epoch']
                    or claim['token_hash']!=hashlib.sha256(token.encode()).hexdigest()
                    or json.loads(claim['plan'])!=value['capacity']['plan']
                    or hashlib.sha256(claim['plan'].encode()).hexdigest()!=claim['fingerprint']):
                raise CapacityError('原查询容量来源或物理计划不同。')
            ledger._samples(json.loads(claim['plan']),parts.registry)
        return claim

    def resources(self,execution,context,producer,registry,*,current=None,retiring=None,discovery=None):
        if current is not None and current!=execution.row['id']:raise ValueError('不能借当前授权忽略另一查询。')
        resources=[];proofs=[]
        for row in self.rows(execution):
            parts,job=self._parts(execution,context,producer,registry,row);claim=self._claim(row,parts)
            retired=json.loads(row['retirement_doc']) if row['retirement_doc'] else None
            closed=row['completion_doc'] is not None or retired is not None
            special=row['id'] in (current,retiring)
            if not closed and not special:raise InstallConflict('原补偿只读查询还有未知资源/容量，须先明确处置。')
            if closed and claim is not None and (claim['state']!='finished' or claim['cursor']!=len(PHASES)):
                raise CapacityError('原查询自己的容量尚未结束。')
            identity=row['container_id'] or (retired or {}).get('observed_container_id')
            if discovery is not None and discovery.query_id==row['id']:identity=discovery.container_id
            if identity is None:
                if job._inspect(job.name) is not None or row['result_doc'] is not None:
                    raise InstallConflict('原查询创建结果未知，不按名称补造CID观察。')
                if closed and claim is not None and retired is None:raise CapacityError('无子任务的查询没有明确处置。')
                continue
            if claim is None:raise CapacityError('原已创建查询缺少原预算。')
            actual=UpgradeNativeInspection._inactive(job)
            if actual['Id']!=identity:raise InstallConflict('原查询精确CID与真实固定合同不同。')
            resources.append(NativeInspectionResource(job.name,identity,actual['State']['Status']))
            if closed and row['result_doc'] is not None:
                actual=job.inspected()
                if actual['Id']!=identity:raise InstallConflict('原完成查询CID不同。')
                receipt=job.receipt(json.loads(row['result_doc']))
                proofs.append(NativeInspectionEvidence(row['id'],row['operation_id'],row['input']['original_container_id'],
                    identity,job.name,receipt,row['result_auth']))
        execution.check();return tuple(resources),tuple(proofs)

    def has_committed_candidate(self,execution):
        """Authenticated metadata selects a phase, never authorizes a write."""
        for row in self.rows(execution):
            if row['result_doc'] is None or row['completion_doc'] is None and row['retirement_doc'] is None:continue
            value=json.loads(row['result_doc'])
            if value.get('action')=='inspect-state':
                if parse_transition_state(execution.transition,value['observation'])['outcome']=='committed':return True
            elif value.get('action')=='inspect':return True
        return False

    def observe(self,execution,identity,container_id):
        if identity!=execution.row['id'] or not _digest(container_id):raise ValueError('只记录本次查询的精确CID。')
        with self.store._write() as db:
            row=self._record(db,execution,db.execute('SELECT * FROM '+self.TABLE+' WHERE id=?',[identity]).fetchone())
            if row['container_id'] is not None:raise InstallConflict('原查询CID不能替换。')
            db.execute('UPDATE '+self.TABLE+' SET container_id=?,observation_auth=? WHERE id=?',
                [container_id,self._mac(b'cid',{'input':row['authentication'],'container_id':container_id}),identity])

    def audit(self,execution,row,kind,extra):
        if kind not in ('completion','retirement'):raise ValueError('未知查询收尾审计。')
        with self.store._write() as db:
            plan,grant=execution._current(db);current=self._record(db,execution,db.execute(
                'SELECT * FROM '+self.TABLE+' WHERE id=?',[row['id']]).fetchone())
            if current!=row:raise InstallConflict('原查询记录在收尾期间变化。')
            if current[kind+'_doc'] is not None:return json.loads(current[kind+'_doc'])
            value={'query_id':row['id'],'query_auth':row['authentication'],'grant_id':grant['id'],
                'grant_auth':grant['authentication'],**extra};doc=_encoded(value).decode()
            db.execute('UPDATE '+self.TABLE+' SET '+kind+'_doc=?,'+kind+'_auth=? WHERE id=?',
                [doc,self._mac(kind.encode(),{'document':doc}),row['id']])
            return value


class CompensationNativeInspection:
    def __init__(self,native_driver):
        from .upgrade_compensation_native import CompensationNativeDriver
        if not isinstance(native_driver,CompensationNativeDriver):raise ValueError('查询需要实际反向native执行器。')
        self.native=native_driver;self.inspector=native_driver.inspector;self.records=CompensationQueryRecords(native_driver.stop.queue)

    def run(self,execution):
        from .upgrade_compensation_native import native_parts,require_root
        from .upgrade_compensation_attempt import CompensationAttemptRecords
        require_root();rows=self.records.rows(execution)
        if any(row['id']==execution.row['id'] for row in CompensationAttemptRecords(self.native.stop.queue).rows(execution)):
            raise InstallConflict('本次授权已用于执行尝试，原生查询需要新的独立授权。')
        own=next((r for r in rows if r['id']==execution.row['id']),None)
        if own is not None:
            scene=self.inspector.inspect(execution,reverse_phase='pending_reverse')
            _,proofs=self.records.resources(execution,scene.components,self.inspector.producer,scene.registry)
            proof=next((p for p in proofs if p.inspection_id==own['id']),None)
            if proof is None:raise InstallConflict('原查询没有可读取的完成事实，不重新执行。')
            return proof
        native=execution.step('database')
        if native is None or native['container_id'] is None or native['result'] is not None:
            raise InstallConflict('只查询已有精确CID而缺少原结果的反向任务。')
        if len(rows)>=64:raise InstallConflict('原补偿只读查询已达数量上限。')
        scene=self.inspector.inspect(execution,reverse_phase='pending_reverse');self.native.stop._peak(execution,scene)
        parts=native_parts(execution,scene.components,self.inspector.producer,scene.registry);parts.capacity()
        state=NATIVE_STATE_INSPECTION_CAPABILITY in parts.job.service.release.capabilities;identity=execution.row['id']
        job=UpgradeJob(parts.job.service,execution.transition,inspect=True,inspection_id=identity,inspect_state=state)
        job.environment=dict(parts.environment)
        if job._inspect(job.name) is not None:raise InstallConflict('新查询名称已有未知资源，未执行。')
        with self.records.store._write() as db:
            plan,grant=execution._current(db);step=execution.operations._steps(db,plan)['database']
            value={'schema_version':1,'id':identity,'operation_id':plan['id'],'operation_auth':plan['authentication'],
                'grant_auth':grant['authentication'],'root_epoch':grant['root_epoch'],'native_auth':step['authentication'],
                'original_container_id':step['container_id'],'transition_hash':parts.contract['transition_hash'],
                'job_name':job.name,'image_id':parts.job.service.image,'environment_hash':parts.contract['environment_hash'],
                'capacity':parts.contract['capacity']}
            doc=_encoded(value).decode();auth=self.records._mac(b'input',{'document':doc})
            db.execute('INSERT INTO upgrade_compensation_native_query(id,operation_id,document,authentication) VALUES(?,?,?,?)',
                [identity,plan['id'],doc,auth])
        ledger=self.records.queue.coordinator.capacity
        budget=value['capacity']['budget'];token=self.records._mac(b'capacity-token',{'input':auth})
        grant=ledger.reserve(parts.registry,identity,value['root_epoch'],token,budget)
        def current(*,ending=False):
            execution.check();parts.check_runtime()
            if ending:
                # The readonly child has already finished. Authenticate its
                # own original claim/mounts, without demanding its full write
                # peak a second time. Parent future-work admission stays strict.
                claim=self.records._claim(self.records.record(execution,identity),parts)
                if claim is None or claim['state']!='active' or claim['cursor']!=0:
                    raise CapacityError('查询收尾失去原预算身份，未释放其他任务。')
            else:ledger.check(grant,parts.registry)
        def verify_scene():
            current();observed=self.inspector.inspect(execution,reverse_phase='pending_reverse',query_current=identity)
            self.native.stop._peak(execution,observed);current()
        verify_scene()
        def created(container_id):self.records.observe(execution,identity,container_id);verify_scene()
        receipt=job.receipt(job.run(parts.environment,on_created=created));current(ending=True)
        row=self.records.record(execution,identity);actual=job.inspected()
        if actual['Id']!=row['container_id']:raise InstallConflict('原查询完成CID不同。')
        proof=NativeInspectionEvidence(identity,value['operation_id'],value['original_container_id'],actual['Id'],job.name,receipt,'')
        sample=_application_snapshot(scene.components.database,scene.components.database_id,scene.components.values,native=True)
        if not isinstance(sample,dict):raise InstallConflict('查询后数据库没有返回明确的原初始化身份。')
        fingerprint=sample.get('initialization_fingerprint')
        if proof.initialization_fingerprint is not None and proof.initialization_fingerprint!=fingerprint:
            raise InstallConflict('查询原初始化身份与实际数据库不同。')
        verify_transition_application_state(scene.components.database,scene.components.database_id,scene.components.values,
            execution.transition,scene.components.paths['media'],fingerprint,
            side='after' if proof.outcome=='committed' else 'before',quiescent=True,
            **({'allow_uninitialized_media':True} if scene.components.version.restore_id is None else {}))
        result=_encoded(receipt).decode()
        with self.records.store._write() as db:
            current_row=self.records._record(db,execution,db.execute('SELECT * FROM upgrade_compensation_native_query WHERE id=?',[identity]).fetchone())
            if current_row!=row or row['result_doc'] is not None:raise InstallConflict('查询完成记录已经变化。')
            db.execute('UPDATE upgrade_compensation_native_query SET result_doc=?,result_auth=? WHERE id=?',
                [result,self.records._mac(b'result',{'input':auth,'container_id':actual['Id'],'document':result}),identity])
        current(ending=True);ledger.complete(grant,parts.registry)
        row=self.records.record(execution,identity);self.records.audit(execution,row,'completion',{'result_auth':row['result_auth']})
        scene=self.inspector.inspect(execution,reverse_phase='pending_reverse')
        _,proofs=self.records.resources(execution,scene.components,self.inspector.producer,scene.registry)
        return next(p for p in proofs if p.inspection_id==identity)

    def retire(self,execution,identity,*,confirmation):
        from .upgrade_compensation_native import require_root
        require_root()
        if confirmation!='RETIRE READONLY COMPENSATION QUERY' or identity==execution.row['id']:
            raise ValueError('需要新授权明确处置另一原只读查询。')
        row=self.records.record(execution,identity)
        with self.records.store._write() as db:
            execution._current(db);creator=execution.operations._grant(db,identity)
        if creator['status'] in ('queued','running') or creator['token_hash'] is not None:
            raise InstallConflict('原查询worker尚未失效，不能处置。')
        if row['retirement_doc'] is not None:
            # This is the old operation receipt, not a fresh physical proof.
            # Every subsequent write still runs resources() over all children.
            return json.loads(row['retirement_doc'])
        discovered=None
        if row['container_id'] is None:
            candidate=discover_candidate(row['input']['job_name'])
            if candidate is not None:discovered=CompensationQueryDiscovery(row['operation_id'],identity,execution.row['id'],candidate)
        scene=self.inspector.inspect(execution,reverse_phase='pending_reverse',query_retiring=identity,query_discovery=discovered)
        parts,job=self.records._parts(execution,scene.components,self.inspector.producer,scene.registry,row)
        claim=self.records._claim(row,parts);actual=job._inspect(job.name);observed=None
        if actual is not None:
            actual=UpgradeNativeInspection._inactive(job);observed=actual['Id']
            expected=row['container_id'] or (discovered.container_id if discovered else None)
            if observed!=expected or claim is None:raise InstallConflict('原查询发现身份或容量未知。')
        elif row['container_id'] is not None or row['result_doc'] is not None:
            raise InstallConflict('已记录原查询消失，不伪造完成。')
        if claim is not None:
            self.records.queue.coordinator.capacity.complete_verified(parts.registry,identity,row['input']['root_epoch'],
                row['input']['capacity']['budget'],check_current=execution.check)
        return self.records.audit(execution,row,'retirement',{'observed_container_id':observed,
            'kind':'inactive_readonly' if observed else 'not_started_no_child'})
