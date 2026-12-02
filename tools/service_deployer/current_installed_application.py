"""Read current ordinary-install resources without inventing restore history.

The initial successful installation and sealed inputs remain immutable. A
published generation selects the approved current image/environment; retained
phase observations do not pretend a stopped app is healthy or a native change
has not committed. No resource creation, start/stop or secret factory occurs.
"""
from dataclasses import dataclass,field,fields
import hashlib
import hmac
import json
from pathlib import Path

from .application_versions import ApplicationVersion,ApplicationVersions,_digest
from .backup_requests import _encoded
from .coordinator import InstallCoordinator,OperationPermit
from .current_restored_application import RetainedDeploymentComponents,CurrentDeploymentComponents,current_environments
from .execution_resources import directory_identity
from .installed_application_origin import _inputs,installed_origin_status
from .local_application import LocalApplication
from .managed_application_upgrade import ManagedApplicationUpgrade
from .managed_backend import ManagedServiceBackend
from .recovery_resources import load_installed_components
from .restore_completion import _application_snapshot,verify_current_application_state
from .restore_continuation import pg_owned_and_quiescent
from .retained_upgrades import retained_resource_ids
from .secrets_store import DeploymentSecrets
from .state import InstallConflict
from .upgrade_catalog import ApprovedServiceRuntimes


@dataclass(frozen=True)
class InstalledApplicationOrigin:
    initial_version:ApplicationVersion
    target:dict=field(repr=False)
    input_hash:str


def installed_application_provenance(coordinator,version,fingerprint,paths,*,permit):
    """Authenticate the original successful install after native versions move."""
    if (not isinstance(coordinator,InstallCoordinator) or not isinstance(version,ApplicationVersion)
            or version.restore_id is not None or not _digest(fingerprint)
            or not isinstance(permit,OperationPermit) or permit.coordinator is not coordinator):
        raise ValueError('普通部署来源需要原控制器、当前版本、初始化身份和部署互斥。')
    permit.check(coordinator.store)
    versions=ApplicationVersions(coordinator,readonly=True)
    history=versions.history(version.deployment_id)
    if not history or history[-1]['version']!=json.loads(version.document()):
        raise InstallConflict('普通部署来源不是当前认证版本。')
    initial=ApplicationVersion(**history[0]['version'])
    if (initial.restore_id is not None or initial.sequence!=0
            or initial.deployment_id!=coordinator.storage.target_instance
            or initial.business_instance_id!=initial.deployment_id
            or initial.application_request_id!=initial.installation_id
            or initial.generation_id!=initial.installation_id):
        raise InstallConflict('原普通安装的业务、部署或初始代次不同。')
    origin=installed_origin_status(coordinator,initial.installation_id)
    if (origin is None or origin['status']!='verified' or origin['head_fingerprint']!=history[0]['fingerprint']
            or origin['epoch']!=initial.root_epoch):
        raise InstallConflict('原普通安装没有认证的初始来源登记。')
    with coordinator.store._write() as db:guard=_inputs(db,initial.installation_id)
    plan=json.loads(guard['plan']);suffix=hashlib.sha256(initial.deployment_id.encode()).hexdigest()[:24]
    if plan.get('instance_id')!=initial.deployment_id or plan.get('release_digest')!=initial.release_digest:
        raise InstallConflict('原普通安装计划不再属于认证初始版本。')
    targets=plan['storage'];storage=coordinator.storage
    for target,expected in plan['storage_identity'].items():
        current=storage.discover(target)
        from .storage_reattachment_state import historical_identity_matches
        if not historical_identity_matches(coordinator,owner_kind='installation',owner_id=initial.installation_id,
                contract_hash=hashlib.sha256(json.dumps(plan,sort_keys=True,separators=(',',':')).encode()).hexdigest(),
                role='source',target=target,path=str(storage.roots[target]),historical=expected,
                actual={key:getattr(current,key) for key in ('device','inode','mount_id')}):
            raise InstallConflict('原普通安装存储根或挂载已变化。')
    expected={'postgres':storage.roots[targets['database']]/('siteos-cv-pg-'+suffix),
        'media':storage.roots[targets['media']]/('siteos-cv-media-'+suffix)/'data',
        'temporary':storage.roots[targets['temporary']]/('siteos-cv-temporary-'+suffix)/'data',
        'service-control':coordinator.store.root/('service-'+suffix)}
    if set(paths)!=set(expected) or any(Path(paths[key])!=path for key,path in expected.items()):
        raise InstallConflict('普通部署的当前资源不是原安装的精确物理目录。')
    media=directory_identity(expected['media'])
    wanted=hmac.digest(coordinator.key,b'installed-application-origin-v1\0'+_encoded({
        'inputs':guard,'initialization_fingerprint':fingerprint,
        'media_identity':{'device':media['device'],'inode':str(media['inode'])}}),'sha256').hex()
    if not hmac.compare_digest(wanted,initial.origin_hash):
        raise InstallConflict('原普通安装输入、初始化身份或媒体目录无法认证。')
    roots={'database':storage.roots[targets['database']],'media':expected['media'].parent,
        'temporary':expected['temporary'].parent,'control':coordinator.store.root}
    target={'deployment_id':initial.deployment_id,'roots':{
        role:{'path':str(path),**directory_identity(path)} for role,path in roots.items()}}
    permit.check(coordinator.store)
    if versions.head(version.deployment_id)!=history[-1]:raise InstallConflict('来源核对期间当前版本已变化。')
    return InstalledApplicationOrigin(initial,target,hashlib.sha256(_encoded(guard)).hexdigest())


def retained_installed_components(coordinator,catalog,version,*,permit,extra_container_ids=()):
    if (not isinstance(coordinator,InstallCoordinator) or not isinstance(catalog,ApprovedServiceRuntimes)
            or not isinstance(version,ApplicationVersion) or version.restore_id is not None
            or not isinstance(permit,OperationPermit) or permit.coordinator is not coordinator
            or not isinstance(extra_container_ids,(tuple,frozenset)) or len(extra_container_ids)>256
            or any(not _digest(value) for value in extra_container_ids)):
        raise ValueError('普通当前资源需要原控制器、批准目录、明确额外CID和互斥授权。')
    permit.check(coordinator.store)
    versions=ApplicationVersions(coordinator,readonly=True)
    with coordinator.store._write() as db:history,transitions=versions._history(db,version.deployment_id)
    if not history or history[-1]['version']!=json.loads(version.document()):
        raise InstallConflict('旧版本不能解析普通当前部署。')
    initial=ApplicationVersion(**history[0]['version'])
    original=coordinator.store.get(initial.installation_id)
    backend=coordinator.backend_factory(original,coordinator.private_initialization(original))
    if not isinstance(backend,ManagedServiceBackend):raise InstallConflict('原普通安装不是受管独立服务。')
    release,runtime=catalog._pair(initial.release_digest)
    if backend.images[1]!=runtime.image_id:raise InstallConflict('原普通安装镜像不属于批准的初始发行物。')
    # Only Root-authenticated published IDs (plus explicit original-step IDs
    # supplied by a private phase observer) are excluded from the old listing.
    # The complete phase/stable inventory still validates their full contracts.
    extras=set(retained_resource_ids(coordinator,version))|set(extra_container_ids)|{version.container_id}
    extras.discard(initial.container_id)
    snapshot,components=load_installed_components(backend,original,release,retained_container_ids=tuple(sorted(extras)),permit=permit,
        coordinator=coordinator)
    service=components['service'];database=components['database'];values=components['values']
    pg_id=snapshot['database']['container']['id']
    if (snapshot.get('ledger_checked') is not True or snapshot.get('unconfirmed_resource_keys')
            or any(row['active'] for row in snapshot.get('jobs',[]))
            or service.network_id!=version.network_id or snapshot['network']['id']!=version.network_id
            or service.loopback_port!=version.loopback_port):
        raise InstallConflict('普通部署原资源、网络或入口未完整核对。')
    paths={'postgres':database.directory,'media':service.media_root,
        'temporary':service.temporary_root,'service-control':service.root}
    identities={key:directory_identity(path) for key,path in paths.items()}
    pg_owned_and_quiescent(database,pg_id,values,initial.installation_id,allow_application=True)
    fingerprint=_application_snapshot(database,pg_id,values,native=True).get('initialization_fingerprint')
    origin=installed_application_provenance(coordinator,version,fingerprint,paths,permit=permit)
    baseline=dict(zip(('runtime','migration'),components['environments'][1:]))
    environments=current_environments(coordinator,DeploymentSecrets(coordinator.store,coordinator.key),version,
        baseline,transition=transitions.get(version.generation_id))
    release,runtime=catalog._pair(version.release_digest)
    if runtime.image_id!=version.image_id:raise InstallConflict('当前普通部署镜像与批准运行包不同。')
    current=ManagedApplicationUpgrade._service(service,release,runtime,
        generation=version.generation_id if version.sequence else None)
    current._validate_image();current._validate_network()
    permit.check(coordinator.store)
    if (identities!={key:directory_identity(path) for key,path in paths.items()}
            or versions.head(version.deployment_id)!=history[-1]):
        raise InstallConflict('普通当前资源在核验期间变化。')
    return RetainedDeploymentComponents(version,origin,current,database,pg_id,values,environments,paths)


def current_installed_components(coordinator,catalog,version,*,permit,extra_container_ids=()):
    from .docker_network import DockerNetwork
    components=retained_installed_components(coordinator,catalog,version,permit=permit,extra_container_ids=extra_container_ids)
    head=ApplicationVersions(coordinator,readonly=True).head(version.deployment_id)
    identities={key:directory_identity(path) for key,path in components.paths.items()}
    service=components.service
    actual=LocalApplication(service).inspect(components.environments['runtime'])
    if (actual is None or actual['Id']!=version.container_id or actual['State'].get('Running') is not True
            or actual['State'].get('Status')!='running'):
        raise InstallConflict('普通当前应用CID或运行状态不同。')
    network=DockerNetwork(instance_id=version.deployment_id,owner_id=service.labels['siteos.conversations.owner'])
    if set(network.validate(version.network_id)['Containers'])!={components.database_id,version.container_id}:
        raise InstallConflict('普通部署网络仍有未经核对的活动资源。')
    fingerprint=_application_snapshot(components.database,components.database_id,components.values,native=True).get('initialization_fingerprint')
    if installed_application_provenance(coordinator,version,fingerprint,components.paths,permit=permit)!=components.origin:
        raise InstallConflict('普通当前部署初始化来源变化。')
    verify_current_application_state(components.database,components.database_id,components.values,version,
        components.paths['media'],fingerprint,allow_uninitialized_media=True)
    if service.health(container_id=version.container_id)!={'status':'ready','instance_id':version.business_instance_id,
            'release_digest':version.release_digest}:
        raise InstallConflict('普通当前应用健康身份不同。')
    if (identities!={key:directory_identity(path) for key,path in components.paths.items()}
            or ApplicationVersions(coordinator,readonly=True).head(version.deployment_id)!=head):
        raise InstallConflict('普通当前资源核验期间发生变化。')
    return CurrentDeploymentComponents(**{item.name:getattr(components,item.name) for item in fields(components) if item.init})
