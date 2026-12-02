"""Current restored deployment observations, preserving original provenance.

Only a trusted root worker uses these private components. Observing resources
does not reserve capacity, make a fresh backup, authorize stop/cutover or prove
the fixed native schema transition; those remain separate upgrade steps.
"""
from dataclasses import dataclass,field
import hashlib
import hmac
import json
from pathlib import Path
from .execution_resources import directory_identity

from .application_versions import ApplicationVersion,ApplicationVersions
from .backup_requests import _encoded
from .state import InstallConflict
from .upgrade_contract import ReleaseTransition,parse_transition


def current_environments(coordinator,vault,version,baseline,*,transition=None):
    """Read-only sealed environments; role/secret changes need another workflow."""
    if (not isinstance(version,ApplicationVersion)
            or not isinstance(baseline,dict) or set(baseline)!={'runtime','migration'}
            or any(not isinstance(value,dict) for value in baseline.values())
            or baseline['runtime'].get('CONVERSATIONS_DB_USER')==baseline['migration'].get('CONVERSATIONS_DB_USER')):
        raise ValueError('当前私有环境需要原部署和分离的业务/迁移角色。')
    if version.sequence==0:
        if transition is not None:raise ValueError('原应用不能绑定后续版本切换。')
        if version.restore_id is None:
            from .environment_snapshot import load_environment
            saved={role:load_environment(vault,version.installation_id,role)
                for role in ('runtime','migration')}
            domain=b'installed-application-environment-v1\0'
        else:
            saved=vault.get('restore-env:'+version.restore_id)
            domain=b'restore-local-application-v1\0'
        expected=baseline
    else:
        if (not isinstance(transition,ReleaseTransition)
                or (transition.request_id,transition.installation_id,transition.instance_id,
                    transition.to_release,transition.to_epoch)
                   !=(version.generation_id,version.installation_id,version.business_instance_id,
                    version.release_digest,version.pg_epoch)
                or hashlib.sha256(transition.document()).hexdigest()!=version.transition_hash):
            raise ValueError('当前私有环境缺少原认证版本转换。')
        versions=ApplicationVersions(coordinator,readonly=True)
        compensation=versions.compensation(version.deployment_id,version.generation_id)
        if compensation is not None:
            if (compensation['version_fingerprint']!=versions._fingerprint(version)
                    or parse_transition(_encoded(compensation['compensation']))!=transition):
                raise InstallConflict('当前补偿环境没有绑定完整认证版本桥。')
            # A compatible reverse uses the newer image as migration driver,
            # but the final application/next backup use the approved old image.
            # Never impersonate a normal upgrade or fall back to its snapshot.
            saved=vault.get('application-compensation-env:'+version.generation_id)
            driver=version.release_digest
        else:
            saved=vault.get('application-upgrade-env:'+version.generation_id)
            driver=transition.to_release if transition.mode=='upgrade' else transition.from_release
        expected={'runtime':{**baseline['runtime'],'CONVERSATIONS_RELEASE_DIGEST':version.release_digest},
            'migration':{**baseline['migration'],'CONVERSATIONS_RELEASE_DIGEST':driver}}
        domain=b'application-upgrade-environment-v1\0'
    if (saved!=expected or not isinstance(saved,dict)
            or not hmac.compare_digest(version.environment_hash,
                hmac.digest(coordinator.key,domain+_encoded({'environment':saved['runtime']}),'sha256').hex())):
        raise InstallConflict('原私有环境、数据库角色或当前版本环境摘要已变化，未生成或覆盖秘密。')
    return {'runtime':dict(saved['runtime']),
        'migration':{**saved['migration'],'CONVERSATIONS_RELEASE_DIGEST':version.release_digest}}


@dataclass(frozen=True)
class RetainedDeploymentComponents:
    version:ApplicationVersion
    origin:object=field(repr=False)
    service:object=field(repr=False)
    database:object=field(repr=False)
    database_id:str
    values:dict=field(repr=False)
    environments:dict=field(repr=False)
    paths:dict=field(repr=False)
    # A current resource observation is deliberately not upgrade admission.
    execution_ready:bool=field(default=False,init=False)


@dataclass(frozen=True)
class CurrentDeploymentComponents(RetainedDeploymentComponents):
    """A live checked current deployment, regardless of original install mode."""


@dataclass(frozen=True)
class RetainedRestoredComponents(RetainedDeploymentComponents):
    """Restored-origin specialization retained for existing private callers."""


@dataclass(frozen=True)
class CurrentRestoredComponents(RetainedRestoredComponents,CurrentDeploymentComponents):
    """Retained identities additionally checked against live current state."""


def retained_restored_components(resumes,catalog,version,*,permit):
    """Resolve actual retained resources using current and historical contracts.

    Requires the root worker's operation permit. No allocation, factory-based
    credential replacement, process start/stop or backup operation occurs here.
    This deliberately does not assert that an old app is running or that PG
    still has the pre-transition native head. A phase-specific observer must
    verify exact retained apps/jobs, complete inventory and current native
    receipt. The distinct return type cannot be used as a live backup context.
    """
    from .application_versions import ApplicationVersions
    from .application_version_origin import restored_application_provenance
    from .coordinator import OperationPermit
    from .managed_restore import ManagedRestoreAdapter
    from .restore_resume import RestoreResumeRequests
    from .upgrade_catalog import ApprovedServiceRuntimes
    from .restore_contract import RestoreBinding
    from .restore_resources import RestoreResources,existing_resource_paths
    from .secrets_store import DeploymentSecrets
    from .postgres_credentials import postgres_credentials
    from .docker_pg import DockerPostgres
    from .docker_service import DockerService
    from .recovery_resources import _directory,_isolated,validate_postgres_mounts
    from .restore_continuation import pg_owned_and_quiescent
    from .restore_completion import _application_snapshot
    if (not isinstance(resumes,RestoreResumeRequests) or not isinstance(catalog,ApprovedServiceRuntimes)
            or not isinstance(version,ApplicationVersion) or version.restore_id is None
            or not isinstance(permit,OperationPermit) or permit.coordinator is not resumes.restores.coordinator
            or not isinstance(resumes.restores.adapter,ManagedRestoreAdapter)):
        raise ValueError('当前恢复资源需要原受管执行器、认证版本、批准运行包和部署互斥授权。')
    adapter=resumes.restores.adapter;coordinator=adapter.coordinator
    permit.check(adapter.store);adapter._require_root()
    versions=ApplicationVersions(coordinator)
    with adapter.store._write() as db:
        history,transitions=versions._history(db,version.deployment_id)
        if not history or history[-1]['version']!=json.loads(version.document()):
            raise InstallConflict('旧应用版本不能解析当前部署。')
        original=resumes.restores._authenticated(db.execute('SELECT * FROM restore_request WHERE id=?',
            [version.restore_id]).fetchone())
        run=db.execute('SELECT * FROM restore_run WHERE request_id=?',[version.restore_id]).fetchone()
        if (original['adapter_hash']!=adapter.binding_digest or run is None or run['state']!='verified'
                or run['request_digest']!=adapter._run_digest(original) or run['result_doc']!=original['result_doc']
                or not hmac.compare_digest(run['result_hash'] or '',adapter._hash({
                    'request_digest':run['request_digest'],'result_doc':run['result_doc']}))):
            raise InstallConflict('原恢复完成和资源代次无法认证。')
        resource_epoch=run['resource_epoch']
        resumes.restores._checked_result(original,json.loads(original['result_doc']))
    source,target=json.loads(original['source_doc']),json.loads(original['target_doc'])
    binding=RestoreBinding(**json.loads(original['result_doc'])['binding'])
    if (binding.deployment_id,binding.business_instance_id,binding.origin_installation_id)!=(
            version.deployment_id,version.business_instance_id,version.installation_id):
        raise InstallConflict('当前版本不属于原恢复部署。')
    adapter.targets.verify_owned(target,reattachment=(coordinator,version.restore_id,hashlib.sha256(_encoded(target)).hexdigest()))
    profile=adapter.profiles[target['database_connection']]
    vault=DeploymentSecrets(adapter.store,coordinator.key)
    owner=vault.get('restore:'+version.restore_id)
    if not owner or owner.get('binding_digest')!=binding.digest():
        raise InstallConflict('原恢复私有身份已变化，不重新生成。')
    marker_key=hmac.digest(coordinator.key,('restore-provision:'+version.restore_id+':'+version.deployment_id).encode(),'sha256')
    class ExistingVault:
        key=marker_key
        def get_or_create(self,label,factory):
            value=vault.get(label)
            if value is None:raise InstallConflict('原数据库秘密缺失，未生成替代凭据。')
            return value
    values=postgres_credentials(ExistingVault(),'managed',version.restore_id,version.deployment_id)
    records=RestoreResources.read_existing(resumes.restores,version.restore_id,resource_epoch)
    paths=existing_resource_paths(binding,target,owner['owner_id'],profile,records,coordinator=coordinator)
    suffix=hashlib.sha256(version.deployment_id.encode()).hexdigest()[:24]
    network_name='siteos-conversations-'+suffix;pg_name='siteos-cv-pg-'+suffix
    network_id=records[network_name]['observed']['id'];pg_id=records[pg_name]['observed']['id']
    if network_id!=version.network_id:raise InstallConflict('当前版本网络与原恢复记录不同。')
    root=target['roots']['database']
    database=DockerPostgres(root=Path(root['path']),instance_id=version.deployment_id,owner_id=owner['owner_id'],
        image=profile['postgres_image'],uid=profile['postgres_uid'],gid=profile['postgres_gid'],
        password=owner['postgres_password'],network=network_name,network_id=network_id,
        expected_root_identity=directory_identity(Path(root['path'])))
    row=database._owned(database._inspect(pg_id) or {})
    if row.get('Id')!=pg_id or row['State'].get('Running') is not True or row['State'].get('Status')!='running':
        raise InstallConflict('原数据库未保持运行，不启动替代数据库。')
    _isolated(row,str(database.uid)+':'+str(database.gid))
    _directory(database.directory,{'instance_id':database.instance_id,'owner_id':database.owner_id,
        'image':database.image},child='postgres',password=owner['postgres_password'])
    validate_postgres_mounts(database,row)
    baseline=adapter._environments(source,target,profile,owner,values,database)
    environments=current_environments(coordinator,vault,version,baseline,transition=transitions.get(version.generation_id))
    release,runtime=catalog._pair(version.release_digest)
    if runtime.image_id!=version.image_id:raise InstallConflict('当前镜像不是该批准源的运行包。')
    service=DockerService(release=release,instance_id=version.business_instance_id,deployment_id=version.deployment_id,
        generation_id=version.generation_id if version.sequence else None,owner_id=owner['owner_id'],image=version.image_id,
        image_contract={'bundle_digest':runtime.bundle_digest,'recipe_digest':runtime.recipe_digest},
        control_root=paths['service-control'],network=network_name,network_id=network_id,loopback_port=version.loopback_port,
        media_root=paths['media'],temporary_root=paths['temporary'])
    service.release.revalidate();service._validate_image();service._validate_network()
    pg_owned_and_quiescent(database,pg_id,values,version.restore_id,allow_application=True)
    fingerprint=_application_snapshot(database,pg_id,values,native=True).get('initialization_fingerprint')
    origin=restored_application_provenance(resumes,version,fingerprint,permit=permit)
    adapter.targets.verify_owned(target,reattachment=(coordinator,version.restore_id,hashlib.sha256(_encoded(target)).hexdigest()))
    if existing_resource_paths(binding,target,owner['owner_id'],profile,records,coordinator=coordinator)!=paths:
        raise InstallConflict('当前资源核对期间目录发生变化。')
    permit.check(adapter.store)
    if versions.head(version.deployment_id)!=history[-1]:raise InstallConflict('当前head在资源核对期间变化。')
    return RetainedRestoredComponents(version,origin,service,database,pg_id,values,environments,paths)


def current_restored_components(resumes,catalog,version,*,permit):
    """Strict live-current wrapper; never used for stopped transition recovery."""
    from dataclasses import fields
    from .application_versions import ApplicationVersions
    from .application_version_origin import restored_application_provenance
    from .docker_network import DockerNetwork
    from .execution_resources import directory_identity
    from .local_application import LocalApplication
    from .restore_completion import _application_snapshot,verify_current_application_state
    components=retained_restored_components(resumes,catalog,version,permit=permit)
    coordinator=resumes.restores.coordinator
    versions=ApplicationVersions(coordinator);head=versions.head(version.deployment_id)
    if head is None or head['version']!=json.loads(version.document()):
        raise InstallConflict('当前head与观察版本不一致。')
    identities={key:directory_identity(path) for key,path in components.paths.items()}
    service=components.service;database=components.database;pg_id=components.database_id
    actual=LocalApplication(service).inspect(components.environments['runtime'])
    if actual is None or actual['Id']!=version.container_id or actual['State']['Running'] is not True:
        raise InstallConflict('当前应用CID或运行状态已变化。')
    if set(DockerNetwork(instance_id=version.deployment_id,
            owner_id=service.labels['siteos.conversations.owner']).validate(version.network_id)['Containers'])!={pg_id,version.container_id}:
        raise InstallConflict('原网络出现未核对的运行进程。')
    fingerprint=_application_snapshot(database,pg_id,components.values,native=True).get('initialization_fingerprint')
    if restored_application_provenance(resumes,version,fingerprint,permit=permit)!=components.origin:
        raise InstallConflict('当前资源检查期间原初始化身份变化。')
    verify_current_application_state(database,pg_id,components.values,version,components.paths['media'],fingerprint)
    if service.health(container_id=version.container_id)!={'status':'ready','instance_id':version.business_instance_id,
            'release_digest':version.release_digest}:raise InstallConflict('当前应用健康身份不同。')
    resumes.restores.adapter.targets.verify_owned(components.origin.target,reattachment=(coordinator,version.restore_id,
        hashlib.sha256(_encoded(components.origin.target)).hexdigest()))
    if identities!={key:directory_identity(path) for key,path in components.paths.items()}:
        raise InstallConflict('当前运行检查期间原目录发生变化。')
    permit.check(coordinator.store)
    if versions.head(version.deployment_id)!=head:raise InstallConflict('当前head在资源核对期间变化。')
    return CurrentRestoredComponents(**{item.name:getattr(components,item.name) for item in fields(components) if item.init})
