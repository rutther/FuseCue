"""Worker-only enrollment of an ordinary successful managed installation.

Historical installs without a native fence or resource ledger are not adopted.
This records the first application generation; it does not authorize upgrades,
freeze live business, reconstruct old receipts, or resolve later generations.
"""
from dataclasses import dataclass,field
import hashlib
import hmac
import json
from pathlib import Path
import time
import uuid

from .application_versions import ApplicationVersion,ApplicationVersions,_digest
from .backup_requests import _encoded,_identity
from .coordinator import InstallCoordinator,OperationPermit
from .local_application import LocalApplication
from .managed_backend import ManagedServiceBackend
from .recovery_resources import load_installed_components
from .release import ServiceRelease,INSTALL_FENCE_CAPABILITY,INSTALL_RECEIPT_CAPABILITY
from .restore_completion import _application_snapshot
from .restore_continuation import pg_owned_and_quiescent
from .state import InstallConflict
from .storage import _checked_directory


def _inputs(db,identity):
    row=db.execute('SELECT * FROM operation WHERE id=?',[identity]).fetchone()
    if (row is None or row['status']!='succeeded' or row['phase']!='health'
            or type(row['epoch']) is not int or row['epoch']<1 or row['lease_hash'] is not None):
        raise InstallConflict('原普通安装尚未成功或执行身份未结束。')
    private=db.execute('SELECT sealed,fingerprint FROM private_parameter WHERE operation_id=?',[identity]).fetchone()
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='execution_resource'").fetchone():
        raise InstallConflict('旧安装没有资源台账，不补造旧历史。')
    ledger=[tuple(r) for r in db.execute('''SELECT epoch,resource_key,kind,contract,fingerprint,observed
        FROM execution_resource WHERE operation_id=? ORDER BY epoch,resource_key LIMIT 513''',[identity])]
    if len(ledger)>512:raise InstallConflict('原安装资源台账超过核验限额。')
    if private is None or not ledger:
        raise InstallConflict('原安装缺少私有输入或资源台账，不补造旧历史。')
    return {'id':identity,'plan':row['plan'],'fingerprint':row['fingerprint'],'epoch':row['epoch'],
        'private_fingerprint':private['fingerprint'],
        'sealed_sha256':hashlib.sha256(bytes(private['sealed'])).hexdigest(),
        'resources_sha256':hashlib.sha256(_encoded(ledger)).hexdigest()}


@dataclass(frozen=True)
class InstalledOriginSnapshot:
    version:ApplicationVersion
    guard:dict=field(repr=False)
    components:dict=field(repr=False)
    # Metadata is not a backup preflight, maintenance lease or write permit.
    execution_ready:bool=field(default=False,init=False)


def inspect_installed_origin(coordinator,operation_id,backend,*,permit):
    if (not isinstance(coordinator,InstallCoordinator) or not isinstance(backend,ManagedServiceBackend)
            or not isinstance(permit,OperationPermit) or permit.coordinator is not coordinator
            or backend.vault.store.path!=coordinator.store.path or backend.storage is not coordinator.storage):
        raise ValueError('普通安装来源需要原控制器、受管后端及当前执行互斥。')
    permit.check(coordinator.store);identity=_identity(operation_id)
    with coordinator.store._write() as db:guard=_inputs(db,identity)
    operation=coordinator.store.get(identity);plan=operation['plan']
    if plan.get('instance_id')!=coordinator.storage.target_instance or plan.get('database_mode')!='managed':
        raise InstallConflict('原普通安装不属于此受管部署。')
    release=coordinator.releases.get(plan.get('release_digest'))
    if not isinstance(release,ServiceRelease):raise InstallConflict('原签名发行物未批准。')
    release=release.revalidate()
    if not {INSTALL_FENCE_CAPABILITY,INSTALL_RECEIPT_CAPABILITY}<=set(release.capabilities):
        raise InstallConflict('旧发行物缺少原生安装回执，不伪造当前版本。')
    # Authenticate the original sealed input, never prepare replacement keys or
    # fresh environments just to pass an observation.
    coordinator.private_initialization(operation)
    snapshot,components=load_installed_components(backend,operation,release,coordinator=coordinator)
    if (snapshot.get('ledger_checked') is not True or snapshot.get('unconfirmed_resource_keys')
            or any(job['active'] for job in snapshot.get('jobs',[]))):
        raise InstallConflict('原普通安装的完整资源台账尚未核对。')
    service=components['service'];pg=components['database'];values=components['values']
    _,runtime,migration=components['environments']
    if (service.release!=release or service.instance_id!=plan['instance_id']
            or service.deployment_id!=plan['instance_id'] or service.image!=backend.images[1]
            or service.network_id!=snapshot.get('network',{}).get('id')
            or snapshot.get('network',{}).get('kind')!='bridge-loopback'
            or not _digest(service.network_id)
            or type(service.loopback_port) is not int or not 1024<=service.loopback_port<=65535
            or runtime.get('CONVERSATIONS_DB_USER')!=values['runtime']
            or migration.get('CONVERSATIONS_DB_USER')!=values['migrator']
            or values['runtime']==values['migrator']):
        raise InstallConflict('普通安装服务、批准入口或分离角色不匹配。')
    app=LocalApplication(service).inspect(runtime)
    if (app is None or app['Id']!=snapshot['application']['container']['id']
            or app['State']['Running'] is not True or app['State']['Status']!='running'
            or snapshot['database']['container']['status']!='running'
            or service.health(container_id=app['Id'])!={'status':'ready','instance_id':plan['instance_id'],
                'release_digest':release.digest}):
        raise InstallConflict('普通安装的实际应用、数据库或健康身份已变化。')
    # Origin enrollment observes an already-running ordinary installation.
    # Check exact role/database ownership without freezing normal sessions.
    pg_owned_and_quiescent(pg,snapshot['database']['container']['id'],values,identity,
        allow_application=True)
    native=_application_snapshot(pg,snapshot['database']['container']['id'],values,native=True,empty_media=True)
    media=_checked_directory(Path(service.media_root));info=media.stat()
    # MediaVolume is created lazily by the service. A genuinely unused initial
    # filesystem has no DB row; do not create fake media or mutate the database
    # merely to record its origin. Both metadata tables and disk must be empty.
    unused_volume=(native.get('volume') is None and native.get('empty_media') is True
        and next(media.iterdir(),None) is None)
    expected_volume={'root_path':'/var/lib/conversations/media','device':info.st_dev,
        'inode':str(info.st_ino),'maintenance_id':None}
    expected={'operation_id':identity,'instance_id':plan['instance_id'],'release_digest':release.digest}
    dynamic=('channels_paused','no_claimed','no_writers','no_other_sessions')
    if (set(native)!={'installation','native','volume','initialization_fingerprint','fence_owned','empty_media',*dynamic}
            or native['installation']!=expected or native['native']!={**expected,'epoch':operation['epoch']}
            or type(native['native']['epoch']) is not int or native['fence_owned'] is not True
            or not _digest(native['initialization_fingerprint'])
            or any(type(native[key]) is not bool for key in (*dynamic,'empty_media'))
            or not (unused_volume or native['volume']==expected_volume)):
        raise InstallConflict('普通安装的原生身份、代次或媒体位置无法核对。')
    after=media.stat()
    if ((info.st_dev,info.st_ino,info.st_mtime_ns,info.st_ctime_ns)!=
            (after.st_dev,after.st_ino,after.st_mtime_ns,after.st_ctime_ns)
            or unused_volume and next(media.iterdir(),None) is not None):
        raise InstallConflict('普通安装媒体目录在来源核验期间发生变化。')
    origin_hash=hmac.digest(coordinator.key,b'installed-application-origin-v1\0'+_encoded({
        'inputs':guard,'initialization_fingerprint':native['initialization_fingerprint'],
        'media_identity':{'device':info.st_dev,'inode':str(info.st_ino)}}),'sha256').hex()
    environment_hash=hmac.digest(coordinator.key,b'installed-application-environment-v1\0'+_encoded({
        'environment':runtime}),'sha256').hex()
    version=ApplicationVersion(deployment_id=plan['instance_id'],business_instance_id=plan['instance_id'],
        installation_id=identity,restore_id=None,application_request_id=identity,generation_id=identity,
        sequence=0,release_digest=release.digest,image_id=service.image,network_id=service.network_id,
        container_id=app['Id'],loopback_port=service.loopback_port,pg_epoch=operation['epoch'],
        root_epoch=operation['epoch'],environment_hash=environment_hash,origin_hash=origin_hash,
        previous_hash=None,transition_hash=None)
    permit.check(coordinator.store)
    with coordinator.store._write() as db:
        if _inputs(db,identity)!=guard:raise InstallConflict('普通安装来源在核验期间已变化。')
    return InstalledOriginSnapshot(version,guard,components)


def enroll_installed_application(coordinator,operation_id,backend,*,permit):
    observed=inspect_installed_origin(coordinator,operation_id,backend,permit=permit)
    versions=ApplicationVersions(coordinator)
    def unchanged(db,current):
        permit.check(coordinator.store)
        if current!=observed.version or _inputs(db,current.installation_id)!=observed.guard:
            raise InstallConflict('普通安装在版本登记前发生变化，未发布指针。')
    return versions.seed(observed.version,permit=permit,validate=unchanged)


def _attempt_mac(coordinator,body):
    return hmac.digest(coordinator.key,b'installed-origin-attempt-v1\0'+_encoded(body),'sha256').hex()


def installed_origin_status(coordinator,operation_id):
    """Bounded public control metadata, never a live-health assertion."""
    identity=_identity(operation_id)
    with coordinator.store._write() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='installation_origin_attempt'").fetchone():return None
        raw=db.execute('SELECT * FROM installation_origin_attempt WHERE installation_id=? ORDER BY created_at DESC,id DESC LIMIT 1',[identity]).fetchone()
    if raw is None:return None
    row=dict(raw);authentication=row.pop('authentication')
    if not hmac.compare_digest(authentication,_attempt_mac(coordinator,row)):
        raise InstallConflict('安装来源核验记录无法认证。')
    if row['status'] not in ('running','verified','needs_review'):raise InstallConflict('安装来源核验状态无效。')
    from .control_protocol import installation_origin
    return installation_origin({k:row[k] for k in ('id','installation_id','epoch','status','head_fingerprint','error_code')},identity)


def capture_installed_origin(coordinator,operation_id,backend,*,previous_id=None):
    """Post-install worker step; failure never rewrites successful installation.

The attempt is durable before inspection. A crash remains visible as running;
it cannot masquerade as verified or trigger reinstalling an already-live app.
"""
    identity=_identity(operation_id)
    existing=installed_origin_status(coordinator,identity)
    if previous_id is None:
        if existing is not None:return existing
    elif (existing is None or existing['id']!=_identity(previous_id) or existing['status']!='needs_review'):
        raise InstallConflict('原来源核验已变化，未再次执行。')
    operation=coordinator.store.get(identity)
    if operation['status']!='succeeded':raise InstallConflict('来源核验不能替代未完成的安装。')
    row={'id':str(uuid.uuid4()),'installation_id':identity,'epoch':operation['epoch'],
        'status':'running','head_fingerprint':None,'error_code':'','created_at':time.time()}
    with coordinator.store._write() as db:
        db.execute('''CREATE TABLE IF NOT EXISTS installation_origin_attempt (
            id TEXT PRIMARY KEY,installation_id TEXT NOT NULL UNIQUE,epoch INTEGER NOT NULL,
            status TEXT NOT NULL,head_fingerprint TEXT,error_code TEXT NOT NULL,created_at REAL NOT NULL,
            authentication TEXT NOT NULL)''')
        if previous_id is not None:
            # An explicit worker repair creates a new observation attempt. Keep
            # the exact authenticated failed record; never rerun installation.
            old=db.execute('SELECT * FROM installation_origin_attempt WHERE id=? AND installation_id=?',
                [previous_id,identity]).fetchone()
            if old is None:raise InstallConflict('原来源核验记录不存在。')
            old=dict(old);authentication=old.pop('authentication')
            if old['status']!='needs_review' or not hmac.compare_digest(authentication,_attempt_mac(coordinator,old)):
                raise InstallConflict('原来源核验无法认证或已变化。')
            db.execute('''CREATE TABLE IF NOT EXISTS installation_origin_attempt_history (
                id TEXT PRIMARY KEY,installation_id TEXT NOT NULL,record_doc TEXT NOT NULL,authentication TEXT NOT NULL)''')
            history=db.execute('SELECT record_doc,authentication FROM installation_origin_attempt_history WHERE installation_id=? LIMIT 129',[identity]).fetchall()
            if len(history)>=128 or any(not hmac.compare_digest(r['authentication'],
                    _attempt_mac(coordinator,json.loads(r['record_doc']))) for r in history):
                raise InstallConflict('原来源核验历史无法认证或达到限额。')
            db.execute('INSERT INTO installation_origin_attempt_history VALUES(?,?,?,?)',
                [old['id'],identity,_encoded(old).decode(),authentication])
            db.execute('''UPDATE installation_origin_attempt SET id=?,installation_id=?,epoch=?,status=?,
                head_fingerprint=?,error_code=?,created_at=?,authentication=? WHERE id=?''',
                [*row.values(),_attempt_mac(coordinator,row),previous_id])
        else:
            db.execute('INSERT INTO installation_origin_attempt VALUES(?,?,?,?,?,?,?,?)',
                [*row.values(),_attempt_mac(coordinator,row)])
    try:
        with coordinator.exclusive_operation() as permit:
            result=enroll_installed_application(coordinator,identity,backend,permit=permit)
        row.update(status='verified',head_fingerprint=result['fingerprint'])
    except Exception:
        row.update(status='needs_review',error_code='origin_verification_required')
    with coordinator.store._write() as db:
        previous=db.execute('SELECT * FROM installation_origin_attempt WHERE id=?',[row['id']]).fetchone()
        old=dict(previous);authentication=old.pop('authentication')
        if (not hmac.compare_digest(authentication,_attempt_mac(coordinator,old))
                or old['status']!='running' or any(old[k]!=row[k] for k in ('installation_id','epoch','created_at'))):
            raise InstallConflict('原安装来源核验代次已变化，未覆盖结果。')
        db.execute('UPDATE installation_origin_attempt SET status=?,head_fingerprint=?,error_code=?,authentication=? WHERE id=?',
            [row['status'],row['head_fingerprint'],row['error_code'],_attempt_mac(coordinator,row),row['id']])
    return installed_origin_status(coordinator,identity)


def interrupt_installed_origins(coordinator):
    """Called only after acquiring the agent OS lease; never fake a heartbeat."""
    changed=0
    with coordinator.store._write() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='installation_origin_attempt'").fetchone():return 0
        rows=db.execute("SELECT * FROM installation_origin_attempt WHERE status='running'").fetchall()
        for raw in rows:
            row=dict(raw);authentication=row.pop('authentication')
            if not hmac.compare_digest(authentication,_attempt_mac(coordinator,row)):
                raise InstallConflict('中断的安装来源记录无法认证，未改写。')
            row.update(status='needs_review',error_code='origin_verification_required')
            db.execute('UPDATE installation_origin_attempt SET status=?,error_code=?,authentication=? WHERE id=?',
                [row['status'],row['error_code'],_attempt_mac(coordinator,row),row['id']])
            changed+=1
    return changed
