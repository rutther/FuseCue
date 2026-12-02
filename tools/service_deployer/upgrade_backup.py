"""Current-deployment fixed backup producer, with a retained upgrade peak.

Private worker component only. The existing signed service_backup CLI creates
its archive; root independently checks the exact job, closed native receipt,
authenticated contents, physical media identity and recovery keys. Historical
backup records/packages are never rewritten to claim current-deployment data.
"""
import base64
from contextlib import closing
from dataclasses import dataclass,field
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import time
import uuid

from . import backup_archive
from .application_upgrades import UpgradeExecution
from .backup_job import BackupJob
from .backup_requests import _encoded,_identity
from .control_files import file_bytes
from .current_restored_application import CurrentDeploymentComponents
from .local_application import LocalApplication
from .release import PG_BACKUP_CLIENT_CAPABILITY
from .restore_completion import _signature,_application_snapshot,verify_current_application_state
from .storage import _checked_directory
from .upgrade_capacity import UpgradeCapacity,UpgradeCapacityHold


def _request_digest(version,key,maximum):
    return hashlib.sha256(_encoded({'kind':'backup','installation':version.installation_id,
        'release':version.release_digest,'root':'/var/lib/conversations/backup',
        'media':'/var/lib/conversations/media','key_fingerprint':hashlib.sha256(key).hexdigest(),
        'extra_keys':{},'max_bytes':maximum})).hexdigest()


def read_backup_receipt(data,request_id,version,key,maximum):
    """Read the closed journal from the original fixed job, never its stdout alone."""
    request_id=_identity(request_id);state=_checked_directory(Path(data)/'state')
    path=state/'install.sqlite3';info=path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or not 0<info.st_size<=32*1024**2
            or (os.name=='posix' and (info.st_uid!=10001 or info.st_mode&0o022
                or state.stat().st_uid!=10001 or state.stat().st_mode&0o077))
            or any(Path(str(path)+suffix).exists() for suffix in ('-wal','-shm','-journal'))):
        raise ValueError('原备份维护记录未关闭或不是受控普通文件。')
    before=_signature(info)
    expected={'instance_id':version.business_instance_id,'request_digest':_request_digest(version,key,maximum)}
    try:
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro&immutable=1',uri=True,timeout=1)) as db:
            db.row_factory=sqlite3.Row;deadline=time.monotonic()+3
            db.set_progress_handler(lambda:int(time.monotonic()>deadline),1000)
            db.execute('PRAGMA query_only=ON')
            if db.execute('PRAGMA quick_check(1)').fetchone()[0]!='ok':raise ValueError()
            rows=db.execute('SELECT id,kind,state,phase,epoch,updated_at,plan FROM maintenance_operation WHERE request_key=? LIMIT 2',[request_id]).fetchall()
            if len(rows)!=1:raise ValueError()
            row=rows[0]
            if (row['kind']!='backup' or row['state']!='succeeded' or row['phase']!='complete'
                    or json.loads(row['plan'])!=expected or type(row['epoch']) is not int or row['epoch']<1
                    or type(row['updated_at']) not in (int,float) or not math.isfinite(row['updated_at'])
                    or row['updated_at']<=0):raise ValueError()
            _identity(row['id']);result={k:row[k] for k in ('id','kind','state','phase','epoch','updated_at')}
    except (sqlite3.Error,ValueError,KeyError,TypeError):
        raise ValueError('原包内记录未证明同一请求和备份策略已完成。') from None
    if (_signature(path.lstat())!=before
            or any(Path(str(path)+suffix).exists() for suffix in ('-wal','-shm','-journal'))):
        raise ValueError('读取期间原包内记录发生变化。')
    return result


def _manifest(manifest,context,receipt,maximum):
    version=context.version;media=_checked_directory(Path(context.service.media_root)).stat()
    metadata=manifest.get('metadata')
    if (not isinstance(metadata,dict) or set(metadata)!={'backup_id','instance_id','installation_id','release_digest','volume'}
            or any(metadata[k]!=v for k,v in {'backup_id':receipt['id'],'instance_id':version.business_instance_id,
                'installation_id':version.installation_id,'release_digest':version.release_digest}.items())):
        raise ValueError('归档不属于当前业务、安装版本或原包内任务。')
    volume=metadata['volume']
    if (not isinstance(volume,dict) or set(volume)!={'root_path','device','inode','references'}
            or volume['root_path']!='/var/lib/conversations/media' or type(volume['device']) is not int
            or volume['device']!=media.st_dev or volume['inode']!=str(media.st_ino)
            or not isinstance(volume['references'],list) or len(volume['references'])>100000):
        raise ValueError('归档附件不是当前物理副本。')
    members={r['name']:r for r in manifest['members']}
    if any(name not in members or members[name]['size']<1 for name in ('database.dump','recovery.json')):
        raise ValueError('归档缺少数据库或密钥恢复材料。')
    identities=set();names=set()
    for row in volume['references']:
        if (not isinstance(row,dict) or set(row)!={'id','storage_ref','status','size_bytes','sha256'}
                or type(row['id']) is not int or not 1<=row['id']<2**63 or row['id'] in identities
                or not isinstance(row['storage_ref'],str) or not re.fullmatch('[a-f0-9]{32}\\.(blob|part)',row['storage_ref'])
                or row['storage_ref'] in names or not isinstance(row['status'],str) or not 1<=len(row['status'])<=64
                or type(row['size_bytes']) is not int or not 0<=row['size_bytes']<=maximum
                or not isinstance(row['sha256'],str) or len(row['sha256'])>64):
            raise ValueError('归档的附件引用结构无效。')
        identities.add(row['id']);names.add(row['storage_ref']);member=members.get('media/'+row['storage_ref'])
        if member is None or (row['status']=='ready' and (member['size'],member['sha256'])!=(row['size_bytes'],row['sha256'])):
            raise ValueError('归档附件与同快照引用不一致。')


def verify_upgrade_backup(execution,context,job,receipt,hold,key,maximum):
    """Authenticated readback after the recorded current-source job has exited."""
    execution.check();hold.check()
    with execution.queue.store._write() as db:
        step=execution._step(db,'backup')
    if (step is None or step['container_id'] is None or job.service is not context.service
            or job.name!=step['contract']['name'] or job.environment!=context.environments['migration']
            or job.labels.get('siteos.conversations.backup-request')!=execution.row['id']
            or job.labels.get('siteos.conversations.backup-contract')!=step['contract_hash']
            or job.inspected()['Id']!=step['container_id']):
        raise ValueError('原备份子任务未绑定当前部署和登记CID。')
    native=read_backup_receipt(job.data,execution.row['id'],context.version,key,maximum)
    if native!=receipt:raise ValueError('包内完成记录与原任务回复不同。')
    folder=_checked_directory(job.data/native['id']);archive=folder/'backup.scb'
    info=archive.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink!=1
            or not 0<info.st_size<=maximum+backup_archive.HEADER_LIMIT+64):
        raise ValueError('当前归档不是限额内独占普通文件。')
    before=_signature(info)
    with archive.open('rb') as stream:size,digest=backup_archive._digest(stream,maximum+backup_archive.HEADER_LIMIT+64)
    verify=job.data/('upgrade-verify-'+execution.row['id'])
    # The entire extraction stays on the admitted backup volume, not /tmp or
    # the smaller control partition. Failed verification retains its evidence.
    manifest=backup_archive.unseal(archive,key,verify,max_bytes=maximum)
    _manifest(manifest,context,native,maximum)
    recovery=json.loads(file_bytes(verify/'recovery.json',limit=256*1024))
    env=context.environments['migration']
    expected={'schema_version':1,'instance_id':context.version.business_instance_id,
        'secret_key':env['CONVERSATIONS_SECRET_KEY'],'health_token':env['CONVERSATIONS_HEALTH_TOKEN'],
        'oidc_key':base64.b64decode(env.get('CONVERSATIONS_OIDC_SIGNING_KEY_B64',''),validate=True).decode(),
        'deployment_keys':{}}
    if not isinstance(recovery,dict) or type(recovery.get('schema_version')) is not int or recovery!=expected:
        raise ValueError('当前归档的密钥恢复材料不匹配，未记录备份成功。')
    if _signature(archive.lstat())!=before:raise ValueError('归档在认证读取期间变化。')
    execution.check();hold.check()
    # Only the exact new extraction created above is disposable. Keep the
    # encrypted archive, native journal, original job and recovery-key copy.
    if verify.resolve(strict=True).parent!=job.data.resolve(strict=True):raise ValueError('验证目录范围无效。')
    shutil.rmtree(verify);backup_archive.sync_directory(job.data)
    old=context.version
    return {'request_id':execution.row['id'],'deployment_id':old.deployment_id,'instance_id':old.business_instance_id,
        'release_digest':old.release_digest,'head_fingerprint':execution.row['expected_head'],'native_epoch':old.pg_epoch,
        'service_operation_id':native['id'],'archive_sha256':digest,'manifest_sha256':hashlib.sha256(_encoded(manifest)).hexdigest(),
        'archive_bytes':size}


@dataclass(frozen=True)
class PreparedUpgrade:
    backup_proof:dict=field(repr=False)
    capacity_hold:UpgradeCapacityHold=field(repr=False)

    def check(self,execution):
        if not isinstance(self.capacity_hold,UpgradeCapacityHold) or self.capacity_hold.execution is not execution:
            raise ValueError('备份准备结果不属于本次原升级执行器。')
        execution.check();self.capacity_hold.check()
        with execution.queue.store._write() as db:
            step=execution._step(db,'backup');row=execution._current(db)
            capacity=execution.queue._capacity_document(row)
            if (step is None or step['result']!=self.backup_proof or capacity is None
                    or capacity['capacity_hash']!=self.capacity_hold.binding_hash or capacity['state']!='held'):
                raise ValueError('原备份完成事实、峰值预留或准备结果不同。')

    def complete(self,execution):
        if self.capacity_hold.execution is not execution or not execution.published:
            raise ValueError('应用发布前不能结束升级峰值。')
        self.capacity_hold.complete()


class UpgradeBackupProducer:
    def __init__(self,capacity,key_file,*,storage=None):
        if not isinstance(capacity,UpgradeCapacity):raise ValueError('当前升级备份需要共享峰值准入。')
        if storage is not None:
            from .upgrade_storage import UpgradeBackupStorage
            if (not isinstance(storage,UpgradeBackupStorage) or storage.coordinator is not capacity.coordinator
                    or storage.budget!=capacity.policy):
                raise ValueError('备份存储与原容量策略必须属于同一可信执行器。')
        self.storage=storage
        self.capacity=capacity;self.key_file=Path(key_file)
        self.key=file_bytes(self.key_file,private=True,limit=32)
        if len(self.key)!=32:raise ValueError('备份恢复密钥必须独立保存为32字节。')

    @staticmethod
    def _require_root():
        if os.name!='posix' or os.geteuid()!=0:raise ValueError('固定备份执行需要Linux部署管理员。')

    @staticmethod
    def _context(execution,context):
        if (not isinstance(execution,UpgradeExecution) or not isinstance(context,CurrentDeploymentComponents)
                or context.version!=execution.original):raise ValueError('备份需要当前认证部署上下文。')
        version=context.version;service=context.service;values=context.values
        if PG_BACKUP_CLIENT_CAPABILITY not in service.release.capabilities:
            raise ValueError('当前批准发行物缺少固定PG备份能力。')
        if ((service.deployment_id,service.instance_id,service.release.digest,service.image,service.network_id)
                !=(version.deployment_id,version.business_instance_id,version.release_digest,version.image_id,version.network_id)
                or Path(service.media_root)!=Path(context.paths['media'])):
            raise ValueError('备份不能使用来源部署的运行合同或附件目录。')
        runtime=context.environments['runtime'];migration=context.environments['migration']
        for env,role in ((runtime,'runtime'),(migration,'migrator')):
            if any(env.get(k)!=v for k,v in {'CONVERSATIONS_INSTANCE_ID':version.business_instance_id,
                    'CONVERSATIONS_RELEASE_DIGEST':version.release_digest,'CONVERSATIONS_DB_NAME':values['database'],
                    'CONVERSATIONS_DB_HOST':context.database.name,'CONVERSATIONS_DB_USER':values[role]}.items()):
                raise ValueError('备份数据库与当前副本或分离角色不同。')
        if values['runtime']==values['migrator']:raise ValueError('备份维护身份不能合并业务角色。')

    @staticmethod
    def _verify_live(execution,context):
        execution.check();service=context.service;version=context.version
        app=LocalApplication(service).inspect(context.environments['runtime'])
        if (app is None or app['Id']!=version.container_id or app['State']['Running'] is not True
                or service.health(container_id=version.container_id)!={'status':'ready',
                    'instance_id':version.business_instance_id,'release_digest':version.release_digest}):
            raise ValueError('备份前后当前应用身份或健康不符。')
        native=_application_snapshot(context.database,context.database_id,context.values,native=True)
        verify_current_application_state(context.database,context.database_id,context.values,version,
            context.paths['media'],native.get('initialization_fingerprint'),
            **({'allow_uninitialized_media':True} if version.restore_id is None else {}))
        execution.check()

    def prepare(self,execution,context,registry=None):
        self._require_root();execution.check();self._context(execution,context)
        if self.storage is not None:
            if registry is not None:raise ValueError('已绑定私有存储策略，不能传入替代容量目录。')
            registry=self.storage.registry(execution,context)
        elif registry is None:raise ValueError('升级备份缺少可信当前存储解析。')
        if not hmac.compare_digest(file_bytes(self.key_file,private=True,limit=32),self.key):
            raise ValueError('原备份恢复密钥已轮换，未采用旧快照继续写入。')
        if execution.queue.coordinator is not self.capacity.coordinator:raise ValueError('容量不属于原部署执行器。')
        with execution.queue.store._write() as db:
            if execution._step(db,'backup') is not None:raise ValueError('原备份意图已存在，需要查回原任务，不能重新创建。')
        self._verify_live(execution,context)
        hold=self.capacity.reserve(execution,registry);hold.check()
        maximum=self.capacity.policy['max_backup_bytes'];service=context.service
        root=registry.roots['backup'];suffix=hashlib.sha256(context.version.deployment_id.encode()).hexdigest()[:24]
        parent=root/('siteos-cv-upgrade-backup-'+suffix);data=parent/'data'
        media=Path(service.media_root).stat();sample=registry.discover('backup')
        storage_hash=execution.queue._mac(b'upgrade-backup-storage-v1\0',{'deployment':context.version.deployment_id,
            'backup_root':str(root),'device':sample.device,'inode':sample.inode,'mount_id':sample.mount_id,
            'key_fingerprint':hashlib.sha256(self.key).hexdigest(),'policy':self.capacity.policy,
            'media':{'path':str(service.media_root),'device':media.st_dev,'inode':media.st_ino}})
        execution.intent('backup',{'name':'siteos-cv-backup-'+uuid.UUID(execution.row['id']).hex[:24],
            'image_id':service.image,'release_digest':service.release.digest,'head_fingerprint':execution.row['expected_head'],
            'max_bytes':maximum,'storage_hash':storage_hash,'capacity_hash':hold.binding_hash})
        hold.check();marker={'instance_id':context.version.deployment_id,'owner_id':service.labels['siteos.conversations.owner'],'purpose':'upgrade-backup'}
        from .recovery_resources import _directory
        try:parent.mkdir(mode=0o700)
        except FileExistsError:
            if _directory(parent,marker,child='data')['status']!='present':raise ValueError('原升级备份目录不完整，未覆盖。')
        else:
            with (parent/'owner.json').open('xb') as stream:stream.write(_encoded(marker));stream.flush();os.fsync(stream.fileno())
            (parent/'owner.json').chmod(0o600);data.mkdir(mode=0o700)
            if os.name=='posix':os.chown(data,10001,10001)
            backup_archive.sync_directory(parent);backup_archive.sync_directory(root)
        _checked_directory(data)
        if os.name=='posix' and (data.stat().st_uid!=10001 or stat.S_IMODE(data.stat().st_mode)!=0o700):
            raise ValueError('当前备份数据目录的服务身份或权限不符。')
        private=execution.queue.store.root/('upgrade-backup-'+execution.row['id']);private.mkdir(mode=0o700,exist_ok=False)
        key_file=private/'recovery.key'
        with key_file.open('xb') as stream:stream.write(self.key);stream.flush();os.fsync(stream.fileno())
        if os.name=='posix':os.chown(key_file,10001,10001)
        key_file.chmod(0o400);backup_archive.sync_directory(private)
        with execution.queue.store._write() as db:step=execution._step(db,'backup')
        job=BackupJob(service,data,key_file,execution.row['id'],step['contract_hash'],maximum)
        def created(identifier):execution.observe('backup',identifier);execution.check();hold.check()
        receipt=job.run(context.environments['migration'],on_created=created)
        proof=verify_upgrade_backup(execution,context,job,receipt,hold,self.key,maximum)
        self._verify_live(execution,context)
        execution.backed_up(proof)
        # The caller must finish/recover the upgrade before completing this
        # hold. Failure here deliberately retains the job, archive and key.
        return PreparedUpgrade(proof,hold)
