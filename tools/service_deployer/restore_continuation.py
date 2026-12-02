"""Read-only proof for the original, never-started final restore container.

Not a generic retry: missing/started/failed children, changed resources or
additional processes preserve the original site and require inspection.
"""
from dataclasses import dataclass,field,asdict
import hashlib
import hmac
import json
from pathlib import Path
import re
from types import SimpleNamespace

from .backup_archive import _digest,HEADER_LIMIT
from .backup_requests import _identity
from .docker_network import DockerNetwork
from .docker_pg import DockerPostgres
from .docker_service import DockerService
from .execution_resources import directory_identity
from .postgres_credentials import postgres_credentials
from .recovery_resources import _directory,_isolated,_read_file,validate_postgres_mounts
from .restore_contract import RestoreBinding
from .restore_job import RestoreJob
from .restore_requests import RestoreRequests
from .restore_resources import RestoreResources,existing_resource_paths
from .secrets_store import DeploymentSecrets
from .state import InstallConflict
from .storage import _checked_directory


@dataclass(frozen=True)
class CreatedRestore:
    identity:str
    resource_epoch:int
    run_epoch:int
    binding:dict=field(repr=False)
    environment:dict=field(repr=False)
    job:object=field(repr=False)
    receipt:dict|None=field(default=None,repr=False)
    container_present:bool=True
    slot:object=field(default=None,repr=False,compare=False)


def pg_owned_and_quiescent(pg,identifier,values,request_id,*,allow_application=False):
    """Fixed bounded catalog query in the exact pinned PG, no writes/terminate."""
    request_id=_identity(request_id)
    if (not isinstance(identifier,str) or not re.fullmatch('[a-f0-9]{64}',identifier)
            or not isinstance(values,dict) or not re.fullmatch('conv_[a-f0-9]{24}',values.get('database',''))
            or values.get('runtime')!=values['database']+'_r' or values.get('migrator')!=values['database']+'_m'
            or not re.fullmatch('[a-f0-9]{64}',values.get('marker','')) or type(allow_application) is not bool):
        raise ValueError('原数据库只读核对身份无效。')
    database,runtime,migrator,marker=(values[k] for k in ('database','runtime','migrator','marker'))
    lock=int.from_bytes(hashlib.sha256(('managed:'+request_id).encode()).digest()[:8],'big',signed=True)
    # Every interpolated value has a closed ASCII/hex shape above; no secrets,
    # caller SQL, URLs, database paths or command fragments are accepted.
    query=f"""SELECT json_build_object(
      'roles_owned',(SELECT count(*)=2 AND bool_and(NOT rolsuper AND NOT rolcreatedb AND NOT rolcreaterole
          AND rolcanlogin AND NOT rolreplication AND NOT rolbypassrls
          AND rolconnlimit=CASE WHEN rolname='{migrator}' THEN 4 ELSE 20 END
          AND shobj_description(oid,'pg_authid') IS NOT DISTINCT FROM '{marker}'
          AND NOT EXISTS(SELECT 1 FROM pg_auth_members a WHERE a.member=r.oid OR a.roleid=r.oid))
          FROM pg_roles r WHERE rolname IN ('{migrator}','{runtime}')),
      'database_owned',(SELECT count(*)=1 AND bool_and(pg_get_userbyid(datdba)='{migrator}'
          AND shobj_description(oid,'pg_database') IS NOT DISTINCT FROM '{marker}' AND NOT datistemplate AND datallowconn)
          FROM pg_database WHERE datname='{database}'),
      'quiescent',(SELECT count(*)=0 FROM pg_stat_activity WHERE datname='{database}' AND pid<>pg_backend_pid()),
      'tracking',current_setting('track_activities')='on',
      'provision_lock_available',pg_try_advisory_lock({lock}))"""
    result=pg._run(['exec','--env','PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=3000 -c lock_timeout=1000',
        identifier,'psql','-X','-A','-t','-q','-U','postgres','-d','postgres','-v','ON_ERROR_STOP=1','-c',query],timeout=15)
    if not isinstance(result.stdout,bytes) or len(result.stdout)>4096:raise InstallConflict('原数据库只读核对响应无效。')
    try:proof=json.loads(result.stdout)
    except ValueError:raise InstallConflict('原数据库只读核对未返回可信结果。') from None
    if (not isinstance(proof,dict) or set(proof)!={'roles_owned','database_owned','quiescent','tracking','provision_lock_available'}
            or type(proof['quiescent']) is not bool
            or any(value is not True for key,value in proof.items() if not (allow_application and key=='quiescent'))):
        raise InstallConflict('原数据库角色归属、连接或执行锁尚未核对通过，未执行还原。')


def created_restore(adapter,request_id,*,permit,running=False):
    return _restore_child(adapter,request_id,permit=permit,running=running,finished=False)


def finished_restore(adapter,request_id,*,permit,running=False):
    return _restore_child(adapter,request_id,permit=permit,running=running,finished=True)


def review_restored_slot(adapter,request_id,*,permit,running=False):
    """Current completed target before local activation, not historical receipt only."""
    return _restore_child(adapter,request_id,permit=permit,running=running,finished=True,activation=True)


def review_activated_slot(adapter,request_id,*,permit,activation_epoch):
    """Original slot with completed native activation, still no Web/sender."""
    if type(activation_epoch) is not int or activation_epoch<1:
        raise ValueError('原包内启用代次无效。')
    return _restore_child(adapter,request_id,permit=permit,running=False,finished=True,
        activation=True,activation_epoch=activation_epoch)


def review_local_application_slot(adapter,request_id,*,permit,activation_epoch,running=False):
    """Before fresh app creation only: original fully verified enabled target."""
    if type(activation_epoch) is not int or activation_epoch<1:
        raise ValueError('原包内启用代次无效。')
    return _restore_child(adapter,request_id,permit=permit,running=running,finished=True,
        activation=True,activation_epoch=activation_epoch,application=True)


def _restore_child(adapter,request_id,*,permit,running,finished,activation=False,activation_epoch=None,application=False):
    permit.check(adapter.store);identity=_identity(request_id)
    control=RestoreRequests(adapter.coordinator,adapter.sources,adapter.targets,adapter)
    with adapter.store._write() as db:
        original=control._authenticated(db.execute('SELECT * FROM restore_request WHERE id=?',[identity]).fetchone())
        run=db.execute('SELECT * FROM restore_run WHERE request_id=?',[identity]).fetchone()
        claim=db.execute('SELECT * FROM maintenance_operation WHERE id=?',[identity]).fetchone()
    recovering=activation_epoch is not None
    expected_state=('running' if running else 'awaiting_cutover') if application else 'needs_recovery' if recovering else 'running' if running else 'awaiting_activation' if activation else 'needs_recovery'
    if (claim is None or claim['kind']!='restore' or claim['state']!=expected_state
            or run is None or run['state'] not in (('inspect_required','restoring','verified') if finished else ('inspect_required','restoring'))
            or (not finished and run['result_doc'] is not None)
            or run['request_digest']!=adapter._run_digest(original) or original['adapter_hash']!=adapter.binding_digest
            or type(run['resource_epoch']) is not int or not 1<=run['resource_epoch']<=run['epoch']<=claim['epoch']):
        raise InstallConflict('原恢复不在可核对的未启动子任务阶段。')
    if activation and (run['state']!='verified' or run['result_doc'] is None
            or original['result_doc']!=run['result_doc']
            or (application and claim['phase']!=('start_local_app' if running else 'local_enabled'))
            or (not application and running and claim['phase']!='activate_local_writes')
            or (not application and recovering and claim['phase']!='activation_inspect_required')):
        raise InstallConflict('本地启用要求已核对的原还原完成凭据和当前执行阶段。')
    source,target=json.loads(original['source_doc']),json.loads(original['target_doc'])
    if run['result_doc'] is not None:
        adapter.inspect(identity)
        control._checked_result(original,json.loads(run['result_doc']))
    adapter.targets.verify_owned(target)
    if not adapter.supported(source,target):raise InstallConflict('原恢复执行策略不再可用。')
    archive=adapter.sources.verify(source)
    with archive.open('rb') as stream:_,archive_hash=_digest(stream,adapter.max_bytes+HEADER_LIMIT+64)
    adapter.sources.verify(source)
    binding=RestoreBinding(**{key:source[key] for key in ('business_instance_id','origin_installation_id',
        'source_backup_id','source_deployment_id','release_digest')},restore_request_id=identity,
        deployment_id=target['deployment_id'],archive_sha256=archive_hash)
    release=adapter.coordinator.releases[source['release_digest']];release.revalidate()
    profile=adapter.profiles[target['database_connection']]
    vault=DeploymentSecrets(adapter.store,adapter.coordinator.key)
    owner=vault.get('restore:'+identity)
    if not owner or owner.get('binding_digest')!=binding.digest():
        raise InstallConflict('原恢复私有身份与认证归档不匹配。')
    marker_key=hmac.digest(adapter.coordinator.key,('restore-provision:'+identity+':'+target['deployment_id']).encode(),'sha256')
    class ExistingVault:
        key=marker_key
        def get_or_create(self,label,factory):
            value=vault.get(label)
            if value is None:raise InstallConflict('原恢复数据库秘密缺失，不会重新生成。')
            return value
    values=postgres_credentials(ExistingVault(),'managed',identity,target['deployment_id'])
    records=RestoreResources.read_existing(control,identity,run['resource_epoch'])
    suffix=hashlib.sha256(target['deployment_id'].encode()).hexdigest()[:24]
    pgname='siteos-cv-pg-'+suffix;networkname='siteos-conversations-'+suffix
    jobname=lambda action:'siteos-cv-job-'+hashlib.sha256((identity+':'+action).encode()).hexdigest()[:24]
    paths=existing_resource_paths(binding,target,owner['owner_id'],profile,records)
    network=DockerNetwork(instance_id=target['deployment_id'],owner_id=owner['owner_id'])
    network_id=records[networkname]['observed']['id'];members=network.validate(network_id)['Containers']
    pg_id=records[pgname]['observed']['id']
    if set(members)!={pg_id}:raise InstallConflict('原恢复网络有其他进程，未启动还原。')
    root=target['roots']['database']
    pg=DockerPostgres(root=Path(root['path']),instance_id=target['deployment_id'],owner_id=owner['owner_id'],
        image=profile['postgres_image'],uid=profile['postgres_uid'],gid=profile['postgres_gid'],
        password=owner['postgres_password'],network=networkname,network_id=network_id,
        expected_root_identity={key:root[key] for key in ('device','inode','mount_id')})
    row=pg._owned(pg._inspect(pg_id) or {})
    if row.get('Id')!=pg_id or row['State'].get('Status')!='running' or row['State'].get('Running') is not True:
        raise InstallConflict('原目标数据库未保持运行，未启动或创建替代数据库。')
    _isolated(row,str(pg.uid)+':'+str(pg.gid))
    _directory(pg.directory,{'instance_id':pg.instance_id,'owner_id':pg.owner_id,'image':pg.image},
               child='postgres',password=owner['postgres_password'])
    validate_postgres_mounts(pg,row)
    environments=adapter._environments(source,target,profile,owner,values,pg)
    if vault.get('restore-env:'+identity)!=environments:raise InstallConflict('原恢复环境已变化，未覆盖。')
    pg_owned_and_quiescent(pg,pg_id,values,identity)
    service=DockerService(release=release,instance_id=source['business_instance_id'],deployment_id=target['deployment_id'],
        owner_id=owner['owner_id'],image=profile['service_image'],image_contract=profile['image_contract'],
        control_root=paths['service-control'],network=networkname,network_id=network_id,
        media_root=paths['media'],temporary_root=paths['temporary'],
        loopback_port=target['network_policy']['port'] if application and target.get('network_policy') else None)
    if service._inspect(service.name) is not None or service._inspect(jobname('provision')) is not None:
        raise InstallConflict('原恢复存在业务进程或未核对准备任务，未启动还原。')
    contract=adapter._hash({'input_hash':original['input_hash'],'epoch':run['resource_epoch'],'archive':archive_hash})
    job=RestoreJob(service,identity,contract,action='restore',data=paths['recovery'],
        key_file=paths['service-control']/'recovery.key',source=paths['authentication']/'source.scb',
        source_sha256=archive_hash,max_bytes=adapter.max_bytes)
    if not hmac.compare_digest(_read_file(job.key_file,32),adapter.sources.recovery_key(source)):
        raise InstallConflict('原恢复密钥副本已变化。')
    job.environment=environments['migration']
    if finished:
        from .restore_manifest import read_manifest
        from .restore_completion import read_service_receipt,verify_restored_data
        actual=job._inspect(job.name)
        if actual is not None:
            actual=job.inspected()
            timestamps=[actual['State'].get(key) for key in ('StartedAt','FinishedAt')]
            if (actual['Id']!=records[job.name]['observed']['id']
                    or any(not isinstance(value,str) or not value or len(value)>128 or value=='0001-01-01T00:00:00Z' for value in timestamps)):
                raise InstallConflict('原已执行子任务身份无法核验，未重新执行。')
        manifest=read_manifest(control,identity,binding)
        receipt=read_service_receipt(paths['recovery'],identity,binding,adapter.sources.recovery_key(source),adapter.max_bytes,
            **({'activation_epoch':activation_epoch} if recovering else {}))
        verify_restored_data(pg,pg_id,values,binding,receipt,paths['media'],manifest,adapter.max_bytes,
            **({'local_enabled':True} if recovering else {}))
        historical=json.loads(run['result_doc']) if run['result_doc'] is not None else None
        if recovering:
            if (historical is None or historical['binding']!=asdict(binding)
                    or historical['operation']['id']!=receipt['id'] or historical['operation']['epoch']!=activation_epoch):
                raise InstallConflict('原启用完成记录与原还原身份、代次不一致。')
        elif historical is not None and historical!={'binding':asdict(binding),'operation':receipt}:
            raise InstallConflict('原已保存凭据与包内完成记录不一致。')
        job._storage_check();adapter.targets.verify_owned(target)
        if read_service_receipt(paths['recovery'],identity,binding,adapter.sources.recovery_key(source),adapter.max_bytes,
                **({'activation_epoch':activation_epoch} if recovering else {}))!=receipt:
            raise InstallConflict('原包内完成记录在核对期间已变化。')
        permit.check(adapter.store)
        slot=None
        if activation:
            def check_slot(*,application_id=None):
                permit.check(adapter.store);release.revalidate();adapter.targets.verify_owned(target)
                adapter.sources.verify(source);job._storage_check()
                for name,path in paths.items():
                    if directory_identity(path)!=records[name]['observed']:
                        raise InstallConflict('启用期间原恢复目录或挂载已变化。')
                if application_id is not None and (not application or not isinstance(application_id,str)
                        or not re.fullmatch('[a-f0-9]{64}',application_id)):
                    raise InstallConflict('本地应用核对身份无效。')
                expected_members={pg_id} if application_id is None else {pg_id,application_id}
                if set(network.validate(network_id)['Containers'])!=expected_members:
                    raise InstallConflict('启用目标出现其他进程，保留原现场。')
                actual_pg=pg._owned(pg._inspect(pg_id) or {})
                if actual_pg.get('Id')!=pg_id or actual_pg['State'].get('Running') is not True:
                    raise InstallConflict('原恢复数据库不再保持就绪。')
                pg_owned_and_quiescent(pg,pg_id,values,identity,allow_application=application_id is not None)
                if vault.get('restore-env:'+identity)!=environments:
                    raise InstallConflict('原恢复运行凭据已变化。')
                if application_id is not None:
                    from .restore_completion import verify_local_application_state
                    verify_local_application_state(pg,pg_id,values,binding,paths['media'])
            slot=SimpleNamespace(check=check_slot,pg=pg,pg_id=pg_id,values=values,manifest=manifest,
                media_root=paths['media'],environment=environments['runtime'],binding=binding,
                check_application=lambda identity:check_slot(application_id=identity))
        return CreatedRestore(records[job.name]['observed']['id'],run['resource_epoch'],run['epoch'],
                              asdict(binding),environments['migration'],job,receipt,actual is not None,slot)
    row=job.inspected(allow_created=True)
    if (row['Id']!=records[job.name]['observed']['id'] or row['State']['Status']!='created'
            or row['State'].get('StartedAt')!='0001-01-01T00:00:00Z'):
        raise InstallConflict('原还原子任务不能证明从未启动，未重复执行。')
    permit.check(adapter.store)
    return CreatedRestore(row['Id'],run['resource_epoch'],run['epoch'],asdict(binding),environments['migration'],job)
