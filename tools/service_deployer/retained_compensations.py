"""Readonly published compensation provenance and retained physical resources.

No active execution, queue constructor, grant, replay or capacity release is
created here. Publication attests the exact closed original/child metadata;
physical contracts and still-existing budget ownership are checked afresh.
"""
from dataclasses import dataclass
import hashlib,json
from pathlib import Path

from .application_upgrades import authenticated_upgrade_step
from .application_versions import ApplicationVersion,_digest
from .backup_requests import _encoded
from .capacity import CapacityError,PHASES
from .local_application import LocalApplication
from .managed_application_upgrade import ManagedApplicationUpgrade
from .release import NATIVE_STATE_INSPECTION_CAPABILITY
from .state import InstallConflict
from .storage import StorageRegistry
from .upgrade_catalog import parse_approval
from .upgrade_compensation_publication import CompensationPublicationRecords
from .upgrade_compensation_state import CompensationOperations
from .upgrade_contract import parse_transition
from .upgrade_job import UpgradeJob
from .upgrade_native_inspection import UpgradeNativeInspection
from .current_restored_application import current_environments
from .upgrade_recovery import STEPS as ORIGINAL_STEPS
from . import retained_business_inspections as business_queries


class CompensationEvidenceRecords:
    """Authentication-only reader. Deliberately has no lifecycle methods."""
    _mac=CompensationOperations._mac
    _signed=CompensationOperations._signed
    _plan=CompensationOperations._plan
    _grant=CompensationOperations._grant
    _steps=CompensationOperations._steps
    _material=CompensationOperations._material
    _material_matches=CompensationOperations._material_matches
    _transition=staticmethod(CompensationOperations._transition)

    def __init__(self,reader):self.queue,self.store=reader,reader.store


@dataclass(frozen=True)
class CompensationHistory:
    publication:dict
    plan:dict
    parent:dict
    original_steps:dict
    steps:dict
    secrets:tuple
    original_children:tuple
    queries:tuple
    attempts:tuple
    original_business_children:tuple=()
    business_steps:tuple=()


def read_history(reader,db,version):
    evidence=CompensationEvidenceRecords(reader)
    publication=CompensationPublicationRecords(evidence,readonly=True).record(db,version.generation_id)
    if publication['version']!=json.loads(version.document()):raise InstallConflict('补偿历史不是此认证版本。')
    plan=evidence._plan(db,version.generation_id)
    parent=reader._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[plan['original_id']]).fetchone())
    names={r[0] for r in db.execute('SELECT step FROM application_upgrade_step WHERE request_id=?',[parent['id']])}
    if not {'backup','old_application','database'}<=names or names-set(ORIGINAL_STEPS):
        raise InstallConflict('补偿原任务缺少必须步骤或存在未知资源。')
    steps={name:authenticated_upgrade_step(reader,db,parent,name) for name in sorted(names)}
    labels=(['restore-env:'+version.restore_id] if version.restore_id else
        ['environment:'+version.installation_id+':'+role for role in ('runtime','migration')])
    labels.extend(('application-upgrade-env:'+parent['id'],'application-compensation-env:'+plan['id']))
    secrets=tuple(dict(r) for r in db.execute('SELECT label,hex(sealed) AS sealed FROM deployment_secret WHERE label IN ('+
        ','.join('?' for _ in labels)+') ORDER BY label',labels))
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")};children=[]
    if 'application_upgrade_native_inspection' in tables:
        for raw in db.execute('SELECT * FROM application_upgrade_native_inspection WHERE upgrade_id=? ORDER BY id',[parent['id']]):
            retired=db.execute('SELECT * FROM application_upgrade_native_inspection_retirement WHERE inspection_id=?',[raw['id']]).fetchone()
            creator=db.execute('SELECT * FROM application_upgrade_recovery WHERE id=?',[raw['id']]).fetchone()
            children.append((dict(raw),dict(retired) if retired else None,dict(creator) if creator else None))
    rows=[]
    for table in ('upgrade_compensation_native_query','upgrade_compensation_native_attempt'):
        values=tuple(dict(r) for r in db.execute('SELECT * FROM '+table+' WHERE operation_id=? ORDER BY id',[plan['id']])) if table in tables else ()
        if len(values)>64:raise InstallConflict('补偿历史子任务超过有界范围。')
        rows.append(values)
    if len(children)>64:raise InstallConflict('补偿原核对历史超过有界范围。')
    from .compensation_business_steps import CompensationBusinessRecords
    return CompensationHistory(publication,plan,parent,steps,evidence._steps(db,plan),secrets,tuple(children),
        *rows,business_queries.history_records(reader,db,parent),
        tuple(CompensationBusinessRecords(reader).rows(db,publication).values()))


def resource_ids(frame,old):
    steps=frame.original_steps
    ids=[old.container_id,steps['backup']['container_id'],steps['database']['container_id'],frame.steps['database']['container_id']]
    if steps.get('new_application') is not None:ids.append(steps['new_application']['container_id'])
    ids.extend(steps[name]['container_id'] for name in ('business_close','business_pause')
        if name in steps and steps[name]['container_id'] is not None)
    for raw,retired,_ in frame.original_business_children:
        identity=raw['container_id'] or (retired or {}).get('observed_container_id')
        if identity is not None:ids.append(identity)
    for raw,retired,_ in frame.original_children:
        audit=json.loads(retired['document']) if retired else {}
        identity=raw['container_id'] or audit.get('observed_container_id')
        if identity is not None:ids.append(identity)
    for row in (*frame.queries,*frame.attempts):
        audit=json.loads(row['retirement_doc']) if row['retirement_doc'] else {}
        identity=row['container_id'] or audit.get('observed_container_id')
        if identity is not None:ids.append(identity)
    ids.extend(row['container_id'] for row in frame.business_steps if row['container_id'] is not None)
    if len(set(ids))!=len(ids) or any(not _digest(v) for v in ids):raise InstallConflict('补偿历史有未知或重复CID。')
    return tuple(ids)


def capacity_check(reader,frame):
    """Same claims; only finished work's active->finished progression allowed."""
    ledger=reader.coordinator.capacity
    if ledger is None:raise CapacityError('补偿历史缺少原共享容量账本。')
    # Root first, closed before the ledger writer. An authenticated completed
    # item cannot later be accepted as active just because publication itself
    # correctly retained the original active claim snapshot.
    from .compensation_cleanup import CleanupRecords
    with reader.store._write() as root:
        cleanup=CleanupRecords(reader)
        cleanup.chain(root,frame.publication);cleanup.completed(root,frame.publication)
        audited={v['claim_id'] for v in cleanup.items(root,frame.publication)}
    with ledger._write() as db:
        ledger._metadata(db)
        for item in frame.publication['capacity']:
            prior=item['claim'];raw=db.execute('SELECT * FROM capacity_claim WHERE operation_id=?',[prior['operation_id']]).fetchone()
            if raw is None:raise CapacityError('补偿历史原预算丢失。')
            actual=dict(raw)
            if (any(actual[k]!=v for k,v in prior.items() if k not in ('state','cursor'))
                    or (actual['state'],actual['cursor']) not in (('active',0),('finished',len(PHASES)))
                    or prior['state']=='finished' and actual['state']!='finished'):
                raise CapacityError('补偿历史预算被另一任务接管或重新开启。')
            if prior['operation_id'] in audited and actual['state']!='finished':raise CapacityError('已审计结束的原预算重新开启。')
            plan=json.loads(prior['plan']);registry=StorageRegistry(frame.parent['deployment_id'],
                {k:Path(v['path']) for k,v in plan['roots'].items()})
            from .historical_capacity import observe_capacity
            observe_capacity(reader.coordinator,actual,registry,owner_id=prior['operation_id'],
                contract_hash=hashlib.sha256(_encoded(item)).hexdigest(),budget=item['budget'])


def inspect_history(reader,coordinator,catalog,context,frame,old,new,transitions,vault,baseline,identities,files):
    from .retained_upgrades import _state,_backup_resources,_inspection_resources,_business_resources
    publication=frame.publication;parent=frame.parent;steps=frame.original_steps;comp=frame.steps
    original=parse_transition(_encoded(publication['original_transition']));reverse=parse_transition(_encoded(publication['compensation_transition']))
    approval=parse_approval(parent['approval_doc']);undo=parse_approval(json.dumps(frame.plan['input']['reverse_approval']))
    if (parent['status']!='needs_recovery' or parent['token_hash'] is not None or parent['phase']!='inspection_required'
            or parent['expected_head']!=new.previous_hash or frame.plan['input']['original_version']!=json.loads(old.document())
            or catalog.approve(old.release_digest,old.image_id,original.to_release,mode=original.mode)!=approval
            or catalog.approve(approval.to_release,approval.to_image,old.release_digest,mode=reverse.mode)!=undo):
        raise InstallConflict('补偿历史不属于该原未发布任务与双向批准版本。')
    old_env=current_environments(coordinator,vault,old,baseline,transition=transitions.get(old.generation_id))
    old_service=ManagedApplicationUpgrade._service(context.service,*catalog._pair(old.release_digest),generation=old.generation_id if old.sequence else None)
    if (steps['old_application']['contract']!={'container_id':old.container_id,'image_id':old.image_id}
            or steps['old_application']['result']!={'container_id':old.container_id,'stopped':True}):raise InstallConflict('补偿原停止凭据不同。')
    _state(LocalApplication(old_service).inspect(old_env['runtime']),old.container_id,'exited')
    job,data,key_file=_backup_resources(reader,coordinator,new,old,old_service,old_env,parent,steps,new.previous_hash,identities,files)
    driver_release,driver_runtime=catalog.driver(approval)
    driver=ManagedApplicationUpgrade._service(context.service,driver_release,driver_runtime)
    saved=vault.get('application-upgrade-env:'+parent['id'])
    expected={'runtime':{**old_env['runtime'],'CONVERSATIONS_RELEASE_DIGEST':approval.to_release},
        'migration':{**old_env['migration'],'CONVERSATIONS_RELEASE_DIGEST':driver_release.digest}}
    if saved!=expected:raise InstallConflict('补偿原升级环境与分离角色不同。')
    native=steps['database'];conversion=UpgradeJob(driver,original);conversion.environment=dict(saved['migration'])
    if native['contract']!={'name':conversion.name,'image_id':driver.image,'transition_hash':hashlib.sha256(original.document()).hexdigest()}:
        raise InstallConflict('补偿原生任务历史合同不同。')
    auxiliary,names,recovered=_inspection_resources(reader,frame.original_children,parent,native,driver,original,saved['migration'])
    business_aux,business_names=business_queries.inspect_resources(reader,frame.original_business_children,
        parent,driver,original,saved['migration'])
    if set(auxiliary)&set(business_aux):raise InstallConflict('补偿原业务和原生查询重复使用CID。')
    auxiliary.update(business_aux);names.update(business_names)
    actual=conversion.inspected() if native['result'] is not None else conversion.inspected_terminal()
    _state(actual,native['container_id'],'exited')
    if native['result'] is None and not recovered:raise InstallConflict('补偿原转换缺少独立查回凭据。')
    if (native['result'] or recovered[-1])!=publication['original_receipt']:raise InstallConflict('补偿原回执与发布来源不同。')
    conversion.receipt({'status':'completed','action':'apply','transition':publication['original_receipt']})
    states={old.container_id:('exited',False),steps['backup']['container_id']:('exited',False),native['container_id']:('exited',False)}
    original_business,business_names=_business_resources(reader,parent,steps,driver,original,saved['migration'])
    if set(states)&set(original_business):raise InstallConflict('补偿原业务任务重复使用CID。')
    states.update(original_business);names.update(business_names)
    names.update((old_service.name,job.name,conversion.name));paths={str(data),str(key_file)}
    if steps.get('new_application') is not None:
        target=steps['new_application'];service=ManagedApplicationUpgrade._service(context.service,*catalog.target(approval),generation=parent['id'])
        stopped=comp.get('stop_target');state=stopped['result']['state'] if stopped and stopped['result'] else None
        env_hash=reader._mac(b'application-upgrade-environment-v1\0',{'environment':saved['runtime']})
        if (state not in ('created','exited') or stopped['container_id']!=target['container_id']
                or stopped['result']!={'container_id':target['container_id'],'state':state,'quiescent':True}
                or target['contract']!={'name':service.name,'image_id':service.image,'release_digest':approval.to_release,
                    'generation_id':parent['id'],'environment_hash':env_hash}):raise InstallConflict('保留失败目标不属于准确停止与环境合同。')
        _state(LocalApplication(service).inspect(saved['runtime'],allow_created=True),target['container_id'],state)
        states[target['container_id']]=(state,False);names.add(service.name)
    elif comp.get('stop_target') is not None:raise InstallConflict('无目标应用却有补偿停止记录。')
    evidence=CompensationEvidenceRecords(reader)
    rev_release,rev_runtime=catalog.driver(undo)
    rev_service=ManagedApplicationUpgrade._service(context.service,rev_release,rev_runtime)
    environment={**old_env['migration'],'CONVERSATIONS_RELEASE_DIGEST':rev_release.digest}
    rev=comp['database'];rev_job=UpgradeJob(rev_service,reverse);rev_job.environment=dict(environment)
    env_hash=evidence._mac(b'native-environment',environment)
    if rev['contract']!={'name':rev_job.name,'image_id':rev_service.image,'transition_hash':hashlib.sha256(reverse.document()).hexdigest(),
            'environment_hash':env_hash,'capacity':rev['contract']['capacity']}:raise InstallConflict('保留反向合同与准确驱动不同。')
    _state(rev_job.inspected() if rev['result'] is not None else rev_job.inspected_terminal(),rev['container_id'],'exited')
    rev_job.receipt({'status':'completed','action':'apply','transition':publication['compensation_receipt']})
    states[rev['container_id']]=('exited',False);names.add(rev_job.name)
    for kind,rows in (('query',frame.queries),('attempt',frame.attempts)):
        for row in rows:
            value=json.loads(row['document']);audit=json.loads(row['retirement_doc']) if row['retirement_doc'] else {}
            identity=row['container_id'] or audit.get('observed_container_id')
            child=UpgradeJob(rev_service,reverse,**({'inspect':True,'inspection_id':row['id'],
                'inspect_state':NATIVE_STATE_INSPECTION_CAPABILITY in rev_service.release.capabilities} if kind=='query' else {'attempt_id':row['id']}))
            child.environment=dict(environment)
            if (value['job_name']!=child.name or value['image_id']!=rev_service.image or value['environment_hash']!=env_hash
                    or value['transition_hash']!=hashlib.sha256(reverse.document()).hexdigest()
                    or value['original_container_id']!=rev['container_id'] or value['native_auth']!=rev['authentication']
                    or value['operation_auth']!=frame.plan['authentication']):raise InstallConflict('补偿子任务不属于原固定转换。')
            if identity is None:
                if child._inspect(child.name) is not None:raise InstallConflict('补偿子任务创建结果未知，不按名字认领。')
                continue
            actual=UpgradeNativeInspection._inactive(child)
            if actual['Id']!=identity:raise InstallConflict('补偿子任务原CID变化。')
            if row['result_doc'] is not None:
                result=json.loads(row['result_doc']);child.receipt(result if kind=='query' else result['receipt'])
                _state(child.inspected(),identity,'exited')
            if identity in states or identity in auxiliary:raise InstallConflict('补偿子任务重复使用CID。')
            states[identity]=(actual['State']['Status'],False);names.add(child.name)
    app=comp['application'];new_service=ManagedApplicationUpgrade._service(context.service,*catalog._pair(new.release_digest),generation=new.generation_id)
    snapshot=vault.get('application-compensation-env:'+new.generation_id)
    env_hash=reader._mac(b'application-upgrade-environment-v1\0',{'environment':old_env['runtime']})
    if (snapshot!={k:dict(v) for k,v in old_env.items()} or app['container_id']!=new.container_id
            or app['contract']['name']!=new_service.name or app['contract']['image_id']!=new.image_id
            or app['contract']['generation_id']!=new.generation_id or app['contract']['release_digest']!=new.release_digest
            or app['contract']['environment_hash']!=env_hash or new.environment_hash!=env_hash):raise InstallConflict('新补偿应用环境或代次不同。')
    from .compensation_business_steps import inspect_resources as inspect_business
    business,business_names=inspect_business(reader,frame,driver,saved['migration'])
    if set(business)&(set(states)|set(auxiliary)):raise InstallConflict('补偿恢复业务子任务重复使用其他CID。')
    states.update(business);names.update(business_names)
    if set(states)&set(auxiliary):raise InstallConflict('补偿历史资源重复。')
    states.update(auxiliary)
    if set(states)!=set(resource_ids(frame,old)):raise InstallConflict('补偿历史清单与认证元数据不同。')
    capacity_check(reader,frame)
    return states,names,paths
