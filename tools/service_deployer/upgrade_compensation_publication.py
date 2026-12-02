"""Publish a verified compensating generation and its audit atomically.

Original failed upgrade/steps remain immutable. Publication fences its grant
and leaves explicitly pending cleanup; no capacity, app, native or old result
is replayed/released. A readback is a historical result, not a live health test.
"""
from dataclasses import asdict,replace
import hashlib,hmac,json,math,time
from pathlib import Path

from .application_versions import ApplicationVersion,_digest
from .backup_requests import BackupRequests,_encoded,_identity
from .capacity import CapacityError,PHASES
from .compensated_versions import committed_fact
from .state import InstallConflict
from .storage import StorageRegistry
from .upgrade_compensation_application import CompensationApplicationDriver,application_parts
from .upgrade_compensation_attempt import CompensationAttemptRecords
from .upgrade_compensation_native import native_parts,require_root
from .upgrade_compensation_query import CompensationQueryRecords
from .upgrade_compensation_state import CompensationExecution
from .upgrade_continuation import _ledger
from .upgrade_contract import parse_transition
from . import retained_business_inspections as business_queries

FIELDS={'schema_version','operation_id','operation_auth','deployment_id','original_id','original_hash',
    'original_snapshot','expected_head','published_head','version','grant_id','grant_auth','root_epoch',
    'original_transition','compensation_transition','original_receipt','compensation_receipt','reverse_source',
    'application_auth','application_result_auth','environment_sealed_hash','material_hash','capacity','created_at'}
CLAIM_FIELDS={'operation_id','instance_id','epoch','token_hash','plan','fingerprint','cursor','state'}


class CompensationPublicationRecords:
    def __init__(self,operations,*,readonly=False):
        self.operations,self.queue,self.store=operations,operations.queue,operations.store
        if type(readonly) is not bool:raise ValueError('发布读取模式必须明确。')
        if readonly:return
        with self.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS upgrade_compensation_publication(
                operation_id TEXT PRIMARY KEY,deployment_id TEXT NOT NULL,document TEXT NOT NULL,authentication TEXT NOT NULL)''')

    def mac(self,document):return self.queue._mac(b'compensation-published-result-v1\0',{'document':document})

    def freeze(self,db,plan):
        """Only immutable evidence used by this publication, not future queues."""
        out={};tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ('upgrade_compensation_grant','upgrade_compensation_step',
                'upgrade_compensation_native_query','upgrade_compensation_native_attempt','upgrade_compensation_application_discovery',
                'upgrade_compensation_attempt_discovery','upgrade_compensation_native_discovery'):
            rows=[dict(r) for r in db.execute('SELECT * FROM '+table+' WHERE operation_id=? ORDER BY rowid',[plan['id']])] if table in tables else []
            if len(rows)>64:raise InstallConflict('补偿发布证据超过有界范围。')
            # Earlier publications had no discovery key in their material
            # envelope. Empty optional schema must not alter historical MACs.
            if table in ('upgrade_compensation_application_discovery','upgrade_compensation_attempt_discovery','upgrade_compensation_native_discovery') and not rows:continue
            out[table]=rows
        probes=[dict(r) for r in db.execute('SELECT * FROM application_upgrade_native_inspection WHERE upgrade_id=? ORDER BY id',
            [plan['original_id']])] if 'application_upgrade_native_inspection' in tables else []
        if len(probes)>64:raise InstallConflict('原查询证据超过有界范围。')
        out['original_probes']=[]
        for probe in probes:
            creator=db.execute('SELECT * FROM application_upgrade_recovery WHERE id=?',[probe['id']]).fetchone()
            retired=db.execute('SELECT * FROM application_upgrade_native_inspection_retirement WHERE inspection_id=?',[probe['id']]).fetchone()
            out['original_probes'].append([probe,dict(creator) if creator else None,dict(retired) if retired else None])
        parent=self.queue._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',
            [plan['original_id']]).fetchone())
        business=business_queries.history_records(self.queue,db,parent)
        if business:
            # Keep older, business-free publication material byte-compatible.
            # These queries have their own finished capacity owner, distinct
            # from the original upgrade and from reverse native queries.
            parser=business_queries._parser(self.queue)
            out['original_business_probes']=[]
            for raw,retired,claim in business:
                row=parser._authenticated(raw)
                creator=db.execute('SELECT * FROM application_upgrade_recovery WHERE id=?',
                    [parser._creator_id(row)]).fetchone()
                out['original_business_probes'].append([raw,retired,claim,dict(creator)])
        sealed=db.execute('SELECT sealed FROM deployment_secret WHERE label=?',['application-compensation-env:'+plan['id']]).fetchone()
        out['environment_sealed_hash']=hashlib.sha256(bytes(sealed[0])).hexdigest() if sealed else None
        return self.operations._mac(b'published-material',out),out['environment_sealed_hash']

    def exists(self,identity):
        with self.store._write() as db:return db.execute('SELECT 1 FROM upgrade_compensation_publication WHERE operation_id=?',[_identity(identity)]).fetchone() is not None

    def record(self,db,identity):
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='upgrade_compensation_publication'").fetchone() is None:
            raise InstallConflict('补偿状态缺少认证发布记录。')
        raw=db.execute('SELECT * FROM upgrade_compensation_publication WHERE operation_id=?',[_identity(identity)]).fetchone()
        if raw is None:raise InstallConflict('原补偿尚无已发布结果。')
        doc=raw['document']
        if (not isinstance(doc,str) or len(doc.encode())>1024**2
                or not hmac.compare_digest(raw['authentication'],self.mac(doc))):raise InstallConflict('补偿发布结果无法认证。')
        v=json.loads(doc)
        if (not isinstance(v,dict) or set(v)!=FIELDS or _encoded(v).decode()!=doc
                or type(v['schema_version']) is not int or v['schema_version']!=1
                or (v['operation_id'],v['deployment_id'])!=(raw['operation_id'],raw['deployment_id'])
                or type(v['created_at']) not in (int,float) or not math.isfinite(v['created_at']) or v['created_at']<=0):
            raise InstallConflict('补偿发布字段无效。')
        o=self.operations;plan=o._plan(db,identity);grant=o._grant(db,v['grant_id']);version=ApplicationVersion(**v['version'])
        parent=self.queue._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[plan['original_id']]).fetchone())
        steps=o._steps(db,plan);app=steps.get('application');material,sealed=self.freeze(db,plan)
        original=parse_transition(_encoded(v['original_transition']));reverse=parse_transition(_encoded(v['compensation_transition']))
        history,transitions=self.queue.versions._history(db,plan['deployment_id'])
        exact=next((h for h in history if h['version']['generation_id']==identity),None)
        from .compensated_versions import records
        bridge=records(self.queue.versions,db,plan['deployment_id']).get(identity)
        if (plan['state']!='published' or v['operation_auth']!=plan['authentication']
                or v['original_id']!=plan['original_id'] or v['original_hash']!=plan['input']['original_hash']
                or v['original_snapshot']!=plan['input']['snapshot_hash'] or not o._material_matches(db,parent,v['original_snapshot'])
                or v['expected_head']!=plan['input']['expected_head']
                or grant['status']!='succeeded' or grant['operation_id']!=identity or grant['authentication']!=v['grant_auth']
                or grant['input']['operation_auth']!=plan['authentication'] or grant['root_epoch']!=v['root_epoch']
                or version.root_epoch!=v['root_epoch'] or version.generation_id!=identity
                or exact is None or exact['version']!=v['version'] or exact['fingerprint']!=v['published_head']
                or version.previous_hash!=v['expected_head'] or bridge is None
                or bridge['unpublished']!=v['original_transition'] or bridge['compensation']!=v['compensation_transition']
                or original!=parse_transition(_encoded(plan['input']['original_transition'])) or reverse!=o._transition(plan)
                or bridge['committed_receipts']!=[committed_fact(original,v['original_receipt'],receipt=True),
                    committed_fact(reverse,v['compensation_receipt'],receipt=True)]
                or app is None or app['authentication']!=v['application_auth'] or app['result_auth']!=v['application_result_auth']
                or app['container_id']!=version.container_id or app['result']!={'container_id':version.container_id,'health':bridge['health']}
                or app['contract']['environment_hash']!=version.environment_hash
                or material!=v['material_hash'] or sealed!=v['environment_sealed_hash'] or not _digest(sealed)):
            raise InstallConflict('补偿发布不属于准确原任务、应用、版本桥或不可变证据。')
        self.validate_manifest(v['capacity'],plan['deployment_id'])
        self.bind_sources(db,v,plan,parent,steps)
        return v

    def bind_sources(self,db,value,plan,parent,steps):
        """A valid MAC cannot turn a different task into this provenance."""
        source=value['reverse_source'];reverse=steps['database'];app=steps['application']
        if not isinstance(source,dict) or set(source)!={'kind','id','authentication'}:
            raise InstallConflict('反向发布来源字段不同。')
        budget=self.queue._capacity_document(parent)
        expected={('original',plan['original_id']):(parent['capacity_authentication'],budget['budget'],budget['plan']),
            ('reverse',plan['id']):(reverse['authentication'],reverse['contract']['capacity']['budget'],reverse['contract']['capacity']['plan']),
            ('application',app['contract']['capacity_id']):(app['authentication'],app['contract']['capacity']['budget'],app['contract']['capacity']['plan'])}
        required=set(expected);selected=None
        if source['kind']=='step':
            if source['id']!=plan['id'] or source['authentication']!=reverse['result_auth']:raise InstallConflict('发布回执引用另一原生步骤。')
            selected=reverse['result']
        for kind,table in (('query','upgrade_compensation_native_query'),('attempt','upgrade_compensation_native_attempt')):
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",[table]).fetchone() is None:continue
            for row in db.execute('SELECT * FROM '+table+' WHERE operation_id=?',[plan['id']]):
                child=json.loads(row['document']);capacity=child['capacity']
                expected[(kind,row['id'])]=(row['authentication'],capacity['budget'],capacity['plan'])
                if row['container_id'] is not None or row['result_doc'] is not None:required.add((kind,row['id']))
                if source['kind']==kind and source['id']==row['id']:
                    if (row['result_auth']!=source['authentication'] or row['result_doc'] is None
                            or child['original_container_id']!=reverse['container_id']
                            or child['native_auth']!=reverse['authentication']
                            or row['completion_doc'] is None and (kind=='attempt' or row['retirement_doc'] is None)):
                        raise InstallConflict('发布回执不属于该已完成的原子任务。')
                    receipt=json.loads(row['result_doc'])
                    if kind=='attempt':receipt=receipt['receipt']
                    selected=receipt['observation']['transition'] if receipt['action']=='inspect-state' else receipt['transition']
        if selected is None or selected!=value['compensation_receipt']:
            raise InstallConflict('发布回执与真实原结果来源不同。')
        seen=set()
        for item in value['capacity']:
            key=(item['kind'],item['claim']['operation_id']);ref=expected.get(key)
            if (ref is None or item['source_auth']!=ref[0] or item['budget']!=ref[1]
                    or json.loads(item['claim']['plan'])!=ref[2]):raise CapacityError('发布预算引用了不同任务或合同。')
            seen.add(key)
        if not required<=seen:raise CapacityError('发布预算清单遗漏已观察的原工作。')

    @staticmethod
    def validate_manifest(items,deployment):
        if not isinstance(items,list) or not 3<=len(items)<=131:raise CapacityError('补偿预算清单无界或缺少原任务。')
        seen=set()
        for item in items:
            if not isinstance(item,dict) or set(item)!={'kind','source_auth','claim','budget'}:raise CapacityError('补偿预算清单字段不同。')
            row=item['claim']
            if (item['kind'] not in ('original','reverse','application','query','attempt') or not _digest(item['source_auth'])
                    or not isinstance(row,dict) or set(row)!=CLAIM_FIELDS or row['instance_id']!=deployment
                    or type(row['epoch']) is not int or row['epoch']<1 or not _digest(row['token_hash'])
                    or not _digest(row['fingerprint']) or not isinstance(row['plan'],str) or not isinstance(item['budget'],dict) or type(row['cursor']) is not int
                    or (row['state'],row['cursor']) not in (('active',0),('finished',len(PHASES)))
                    or hashlib.sha256(row['plan'].encode()).hexdigest()!=row['fingerprint']):raise CapacityError('补偿预算清单的原身份或状态不同。')
            _identity(row['operation_id'])
            if row['operation_id'] in seen:raise CapacityError('补偿预算清单引用重复任务。')
            seen.add(row['operation_id'])

    def check_capacity(self,items,deployment):
        self.validate_manifest(items,deployment);ledger=self.queue.coordinator.capacity
        with ledger._write() as db:
            ledger._metadata(db)
            for item in items:
                expected=item['claim'];actual=db.execute('SELECT * FROM capacity_claim WHERE operation_id=?',[expected['operation_id']]).fetchone()
                if actual is None or dict(actual)!=expected:raise CapacityError('补偿发布前原预算持有者发生变化。')
                plan=json.loads(expected['plan']);registry=StorageRegistry(deployment,{k:Path(v['path']) for k,v in plan['roots'].items()})
                if ledger._plan(registry,item['budget'])!=plan:raise CapacityError('补偿预算和原物理计划不同。')
                ledger._samples(plan,registry)


class CompensationPublisher:
    def __init__(self,application_driver):
        if not isinstance(application_driver,CompensationApplicationDriver):raise ValueError('发布需要实际补偿应用执行器。')
        self.application=application_driver;self.native=application_driver.native;self.queue=self.native.stop.queue
        self.records=CompensationPublicationRecords(self.queue.compensations)

    def get(self,identity,*,actor_digest,session_digest):
        BackupRequests._bindings(actor_digest,session_digest)
        with self.queue.store._write() as db:
            v=self.records.record(db,identity);head=self.queue._head(db,v['deployment_id'])
            self.queue.authorize(db,ApplicationVersion(**head['version']),actor_digest,session_digest,write=False)
            from .compensation_cleanup import CleanupRecords
            pending=CleanupRecords(self.queue).completed(db,v) is None
        version=v['version']
        return {'operation_id':v['operation_id'],'original_id':v['original_id'],'deployment_id':v['deployment_id'],
            'state':'published','head_fingerprint':v['published_head'],'generation_id':version['generation_id'],
            'container_id':version['container_id'],'release_digest':version['release_digest'],'pg_epoch':version['pg_epoch'],
            'root_epoch':version['root_epoch'],'maintenance_pending':pending,'is_current':head['fingerprint']==v['published_head']}

    def _manifest(self,execution,scene):
        q=self.queue;o=execution.operations;result=[]
        def add(kind,source,claim,budget):
            if claim is not None:result.append({'kind':kind,'source_auth':source,'claim':dict(claim),'budget':budget})
        with q.store._write() as db:
            plan,_=execution._current(db);parent=q._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[plan['original_id']]).fetchone())
            original=q._capacity_document(parent);app=o._steps(db,plan)['application'];reverse=o._steps(db,plan)['database']
        add('original',parent['capacity_authentication'],_ledger(q,parent['id']),original['budget'])
        parts=native_parts(execution,scene.components,self.native.inspector.producer,scene.registry)
        add('reverse',reverse['authentication'],parts.capacity(check_space=False),parts.contract['capacity']['budget'])
        ap=application_parts(execution,scene.components,self.native.inspector.producer,scene.registry,require_saved=True)
        add('application',app['authentication'],ap.claim(),ap.contract['capacity']['budget'])
        for kind,records in (('query',CompensationQueryRecords(q)),('attempt',CompensationAttemptRecords(q))):
            for row in records.rows(execution):
                child_parts,_=records._parts(execution,scene.components,self.native.inspector.producer,scene.registry,row)
                add(kind,row['authentication'],records._claim(row,child_parts),row['input']['capacity']['budget'])
        self.records.check_capacity(result,plan['deployment_id']);return result

    def _reverse_receipt(self,execution,scene):
        step=execution.step('database')
        if step['result'] is not None:return step['result'],{'kind':'step','id':execution.row['operation_id'],'authentication':step['result_auth']}
        for kind,records in (('query',CompensationQueryRecords(self.queue)),('attempt',CompensationAttemptRecords(self.queue))):
            _,proofs=records.resources(execution,scene.components,self.native.inspector.producer,scene.registry)
            for proof in proofs:
                if proof.outcome=='committed' and proof.original_container_id==step['container_id']:
                    identity=proof.inspection_id if kind=='query' else proof.attempt_id
                    return proof.transition_receipt,{'kind':kind,'id':identity,'authentication':proof.authentication}
        raise InstallConflict('没有准确已提交的反向回执，不能发布。')

    def publish(self,execution):
        require_root()
        if not isinstance(execution,CompensationExecution) or execution.operations.queue is not self.queue:
            raise ValueError('发布授权不属于此补偿执行器。')
        identity=execution.row['operation_id'];actor=execution.row['input']['actor_hash'];session=execution.row['input']['session_hash']
        if self.records.exists(identity):return self.get(identity,actor_digest=actor,session_digest=session)
        q=self.queue;o=execution.operations;plan=execution.check();app=execution.step('application')
        if app is None or app['result'] is None:raise InstallConflict('补偿应用尚无准确完成结果。')
        with q.store._write() as db:
            execution._current(db);before,_=self.records.freeze(db,plan)
        scene=self.native.inspector.inspect_application_readback(execution,application_phase='after_start')
        self.native.stop._peak(execution,scene,check_space=False)
        capacity=self._manifest(execution,scene);reverse,source=self._reverse_receipt(execution,scene)
        original=parse_transition(_encoded(plan['input']['original_transition']));transition=execution.transition
        old=ApplicationVersion(**plan['input']['original_version']);health=app['result']['health']
        version=replace(old,sequence=old.sequence+1,generation_id=identity,container_id=app['container_id'],
            pg_epoch=transition.to_epoch,root_epoch=execution.row['root_epoch'],environment_hash=app['contract']['environment_hash'],
            previous_hash=plan['input']['expected_head'],transition_hash=hashlib.sha256(transition.document()).hexdigest())
        def finish(db,value):
            current,grant=execution._current(db);now_app=o._steps(db,current)['application'];now,_=self.records.freeze(db,current)
            if now!=before or now_app!=app:raise InstallConflict('发布前补偿材料发生变化。')
            self.records.check_capacity(capacity,current['deployment_id'])
            db.execute("UPDATE upgrade_compensation_grant SET status='succeeded',token_hash=NULL WHERE id=?",[grant['id']])
            db.execute("UPDATE upgrade_compensation_operation SET state='published' WHERE id=?",[identity])
            db.execute("UPDATE maintenance_operation SET state=?,phase='compensation_cleanup_pending',token_hash=NULL,updated_at=? WHERE id=?",
                ['awaiting_cutover' if old.restore_id is not None else 'needs_recovery',time.time(),old.restore_id or current['original_id']])
            material,sealed=self.records.freeze(db,current)
            document={'schema_version':1,'operation_id':identity,'operation_auth':current['authentication'],'deployment_id':current['deployment_id'],
                'original_id':current['original_id'],'original_hash':current['input']['original_hash'],'original_snapshot':current['input']['snapshot_hash'],
                'expected_head':current['input']['expected_head'],'published_head':q.versions._fingerprint(value),'version':asdict(value),
                'grant_id':grant['id'],'grant_auth':grant['authentication'],'root_epoch':grant['root_epoch'],
                'original_transition':asdict(original),'compensation_transition':asdict(transition),'original_receipt':scene.original_receipt,
                'compensation_receipt':reverse,'reverse_source':source,'application_auth':app['authentication'],'application_result_auth':app['result_auth'],
                'environment_sealed_hash':sealed,'material_hash':material,'capacity':capacity,'created_at':time.time()}
            doc=_encoded(document).decode()
            if len(doc.encode())>1024**2:raise InstallConflict('补偿发布记录超过已预留的有界控制体积。')
            db.execute('INSERT INTO upgrade_compensation_publication VALUES(?,?,?,?)',[identity,current['deployment_id'],doc,self.records.mac(doc)])
        q.versions.append_compensated(version,original,transition,scene.original_receipt,reverse,health,
            expected_head=plan['input']['expected_head'],permit=execution.permit,validate=finish)
        return self.get(identity,actor_digest=actor,session_digest=session)
