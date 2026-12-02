"""Root-only offline recovery for the authenticated current managed deployment.

No Web/IPC issuing entry. prepare records the original scene before stopping
anything. run/resume keeps the original operation, lease and container IDs. The
ordinary upgrade/backup no-writer gates are deliberately unchanged.
"""
import argparse,hashlib,json,os,re,stat,subprocess,time
from pathlib import Path
from .agent import AgentLease
from .application_versions import ApplicationVersion
from .configuration import load_agent
from .current_deployment import retained_deployment_components
from .docker_control import DockerControl
from .local_application import LocalApplication
from .media_recovery_database_jobs import MediaRecoveryDatabaseJobs
from .media_recovery_payload import encoded
from .media_recovery_state import MediaRecoveryState,PHASES
from .offline_media import _host_view,process_identity,owner_is_dead,OfflineMediaVolume
from .release import verify_release
from .restore_completion import _application_snapshot
from .state import InstallConflict
from .storage import _checked_directory


def _control_pair(original):
    if (not isinstance(original,dict) or len(original)!=2
            or any(type(value) is not bool for value in original.values())):raise ValueError('invalid_original_control_pair')
    agents=[unit for unit in original if isinstance(unit,str) and re.fullmatch('siteos-cv-[a-f0-9]{12}-agent.service',unit)]
    if len(agents)!=1:raise ValueError('invalid_original_control_pair')
    agent=agents[0];web=agent.replace('-agent.','-web.')
    if set(original)!={agent,web}:raise ValueError('invalid_original_control_pair')
    return agent,web


def stop_controls(units,original):
    agent,web=_control_pair(original)
    # The original intent authorizes stopping both known units. Never start an
    # originally-off unit as compensation, even if PartOf stopped its sibling.
    for unit in (web,agent):
        if units.active(unit):
            if not original[unit]:raise InstallConflict('原先关闭的控制单元已被外部开启，需核对。')
            units.stop(unit)
    if any(units.active(unit) for unit in (agent,web)):raise InstallConflict('原控制单元尚未停止。')


def restore_controls(units,original):
    agent,web=_control_pair(original)
    for unit in (agent,web):
        active=units.active(unit)
        if active and not original[unit]:raise InstallConflict('原先关闭的控制单元已变化，未自动接管。')
        if original[unit] and not active:units.start(unit)
    if {unit:units.active(unit) for unit in (agent,web)}!=original:raise InstallConflict('原控制单元尚未按原状态恢复。')


class SystemdUnits:
    def _run(self,args):
        try:result=subprocess.run(['systemctl',*args],capture_output=True,timeout=90)
        except (OSError,subprocess.TimeoutExpired):raise InstallConflict('原控制单元观察或操作结果未知；未按超时重试。') from None
        if result.returncode:raise InstallConflict('原控制单元操作失败；未操作其他单元。')
        return result.stdout
    def active(self,unit):
        value=self._run(['show','--property=ActiveState','--value',unit]).strip()
        if value not in (b'active',b'inactive',b'failed'):raise InstallConflict('原控制单元正处于变化中。')
        return value==b'active'
    def stop(self,unit):self._run(['stop',unit])
    def start(self,unit):self._run(['start',unit])


def allowed_media_fences(phase,operation):
    index=PHASES.index(phase)
    if phase in ('fence_intent','finish_intent'):return None,operation
    if PHASES.index('fenced')<=index<PHASES.index('finish_intent'):return (operation,)
    return (None,)


def no_other_media_writers(control,media,allowed_ids):
    """Read-only inventory; no unrelated container is stopped or disconnected."""
    root=Path(media).resolve(strict=True)
    def identities():
        raw=control._run(['ps','--all','--quiet','--no-trunc']).stdout
        if not isinstance(raw,bytes) or len(raw)>65536:raise InstallConflict('主机容器清单超出核对预算。')
        rows=raw.decode('ascii').split()
        if len(rows)>512 or len(set(rows))!=len(rows) or any(re.fullmatch('[a-f0-9]{64}',row) is None for row in rows):
            raise InstallConflict('主机容器身份清单无效。')
        return rows
    before=identities()
    for identity in before:
        row=control._inspect(identity)
        if not row or row.get('Id')!=identity:raise InstallConflict('核对期间容器清单发生变化。')
        state=row.get('State',{}).get('Status')
        if state not in ('created','running','paused','restarting','removing','exited','dead'):
            raise InstallConflict('容器执行状态未知。')
        if identity in allowed_ids or state in ('exited','dead'):continue
        mounts=row.get('Mounts')
        if not isinstance(mounts,list):raise InstallConflict('容器挂载清单无效。')
        for mount in mounts:
            if mount.get('Type')=='tmpfs':continue
            source=mount.get('Source')
            if not isinstance(source,str) or not Path(source).is_absolute():raise InstallConflict('容器挂载来源无效。')
            source=Path(source).resolve(strict=False)
            if source==root or source in root.parents or root in source.parents:
                raise InstallConflict('另有活跃容器能够访问原媒体卷；未自动停止它。')
    if identities()!=before:raise InstallConflict('核对期间容器清单发生变化。')


def _helpers():
    # The controller carrier signs both exact public files, so interrupted media
    # can be recovered on its OLD application image before an ordinary upgrade.
    source=Path(__file__).resolve().parents[2];release_root=source.parent
    release=verify_release(source,(release_root/'release.json').read_bytes(),
        (release_root/'release.sig').read_bytes(),(release_root/'publisher.pub').read_bytes())
    bundle=source/'tools/service_deployer/media_recovery_runtime'
    files=json.loads(release.document)['files']
    hashes={name:files['tools/service_deployer/media_recovery_runtime/'+name] for name in ('worker.py','database.py')}
    return bundle,hashes,hashlib.sha256(encoded(hashes)).hexdigest()


def _loaded(config):
    _host_view()
    loaded=load_agent(Path(config));agent=loaded.agent;queue=agent.application_upgrades
    if queue is None:raise InstallConflict('原部署未配置认证应用版本。')
    return agent,queue,MediaRecoveryState(agent.store,agent.coordinator.key)


def prepare(config,media_root,key):
    agent,queue,journal=_loaded(config);bundle,hashes,digest=_helpers()
    head=queue.versions.head(agent.storage.target_instance)
    if head is None:raise InstallConflict('没有当前认证应用版本。')
    version=ApplicationVersion(**head['version']);control=DockerControl()
    row=control._inspect(version.container_id)
    if (not row or row.get('Id')!=version.container_id or row.get('Image')!=version.image_id
            or row.get('State',{}).get('Status') not in ('running','exited')):
        raise InstallConflict('原应用CID、镜像或运行状态未知。')
    media=_checked_directory(Path(media_root));info=media.stat()
    mounts=[m for m in row.get('Mounts',[]) if m.get('Destination')=='/var/lib/conversations/media']
    if len(mounts)!=1 or mounts[0].get('Source')!=str(media) or mounts[0].get('RW') is not True:
        raise InstallConflict('Root选择的媒体卷不是原应用实际挂载；未写业务数据。')
    prefix='siteos-cv-'+hashlib.sha256(version.deployment_id.encode()).hexdigest()[:12]
    units=SystemdUnits();original={prefix+'-'+kind+'.service':units.active(prefix+'-'+kind+'.service') for kind in ('agent','web')}
    scene={'version':head['version'],'head_fingerprint':head['fingerprint'],'running':row['State']['Running'],
        'started_at':row['State']['StartedAt'],'helper_digest':digest,'control_units':original,
        'media':{'path':str(media),'device':info.st_dev,'inode':str(info.st_ino),
            'uid':info.st_uid,'gid':info.st_gid,'mode':stat.S_IMODE(info.st_mode)}}
    def guard(db):
        # Snapshot collection is not execution authority. The same transaction
        # checks current provenance/work, then reserves the existing maintenance
        # row before any control/app stop. Full physical proof is below Lease.
        current=queue._head(db,version.deployment_id)
        if current!=head:raise InstallConflict('采集原现场期间应用指针已变化。')
        queue._ready_root(db,version)
        if db.execute("SELECT 1 FROM application_upgrade_request WHERE deployment_id=? AND expected_head=? AND status IN ('queued','running','needs_recovery')",
                [version.deployment_id,head['fingerprint']]).fetchone():
            raise InstallConflict('原应用已有待执行或待恢复升级；未暂停控制进程。')
    return journal.create(key,scene,before_create=guard)


def _wait_original_helpers(journal,identity,control):
    # A prior Root owner may die while its helper still runs. Observe original
    # authenticated CIDs before any resolver that requires no other DB clients.
    # This is read-only discovery, not authority to adopt/start a job.
    record=journal.record(identity)
    if PHASES.index(record['phase'])>=PHASES.index('media_finished'):return
    for event in record['jobs']:
        if event['step']!='created':continue
        while True:
            row=control._inspect(event['container_id'])
            if not row or row.get('Id')!=event['container_id']:raise InstallConflict('原维护任务容器缺失，需核对。')
            labels=row.get('Config',{}).get('Labels',{})
            if (labels.get('siteos.conversations.media-operation')!=identity
                    or labels.get('siteos.conversations.media-request')!=event['contract_hash']):
                raise InstallConflict('原维护任务标识已变化。')
            if row['State']['Status'] in ('exited','dead','created'):break
            if row['State']['Status'] not in ('running','paused','restarting','removing'):
                raise InstallConflict('原维护任务状态未知。')
            time.sleep(1)


class RootMediaRecovery:
    def __init__(self,agent,queue,journal,identity,token,permit):
        self.agent,self.queue,self.journal=agent,queue,journal
        self.identity,self.token,self.permit=identity,token,permit
        self.record=journal.record(identity);self.scene=self.record['scene'];self.version=ApplicationVersion(**self.scene['version'])
        self.bundle,self.hashes,digest=_helpers()
        if digest!=self.scene['helper_digest']:raise InstallConflict('原受信恢复工具已变化。')
        extras={event['container_id'] for event in self.record['jobs'] if 'container_id' in event}
        if PHASES.index(self.record['phase'])>=PHASES.index('media_finished'):
            # Terminal helpers may already have been removed after durable
            # cleanup intent. Earlier phases still require every original CID.
            control=DockerControl();extras={identity for identity in extras if control._inspect(identity) is not None}
        extras=tuple(sorted(extras))
        self.context=retained_deployment_components(agent.restore_resumes,queue.catalog,self.version,permit=permit,extra_container_ids=extras)
        self.service=self.context.service;self.environment=self.context.environments['runtime'];self.app=LocalApplication(self.service)
        if Path(self.context.paths['media'])!=Path(self.scene['media']['path']):raise InstallConflict('原媒体卷不属于当前认证来源。')
        self.fingerprint=_application_snapshot(self.context.database,self.context.database_id,self.context.values,native=True)['initialization_fingerprint']
        self.jobs=MediaRecoveryDatabaseJobs(journal,identity,token,self.service,self.bundle,self.hashes,
            environment=self.environment,check_current=self.check)
        self.check()

    def phase(self):return self.journal.record(self.identity)['phase']
    def advance(self,phase,evidence=None):return self.journal.advance(self.identity,self.token,phase,evidence)

    def check(self):
        self.permit.check(self.agent.store);record=self.journal.record(self.identity)
        if record['state']!='running':raise InstallConflict('原附件恢复执行者已失效。')
        head=self.queue.versions.head(self.version.deployment_id)
        if head is None or (head['fingerprint'],head['version'])!=(self.scene['head_fingerprint'],self.scene['version']):
            raise InstallConflict('原应用指针已变化。')
        _host_view();root=_checked_directory(Path(self.scene['media']['path']));info=root.stat();expected=self.scene['media']
        if (info.st_dev,str(info.st_ino),info.st_uid,info.st_gid,stat.S_IMODE(info.st_mode))!=(
                expected['device'],expected['inode'],expected['uid'],expected['gid'],expected['mode']):
            raise InstallConflict('原媒体卷或权限已变化。')
        app=self.app.inspect(self.environment)
        if not app or app['Id']!=self.version.container_id:raise InstallConflict('原应用CID已变化。')
        index=PHASES.index(record['phase']);started=PHASES.index('app_start_intent')
        if index<started and app['State']['StartedAt']!=self.scene['started_at']:
            raise InstallConflict('原应用被外部重启，需重新核对原writer。')
        if PHASES.index('app_stopped')<=index<started and app['State']['Running']:
            raise InstallConflict('原应用仍运行或被外部重启，未恢复文件。')
        sample=_application_snapshot(self.context.database,self.context.database_id,self.context.values,native=True)
        identity={'operation_id':self.version.installation_id,'instance_id':self.version.business_instance_id,
            'release_digest':self.version.release_digest}
        if (sample.get('installation')!=identity or sample.get('native')!={**identity,'epoch':self.version.pg_epoch}
                or sample.get('initialization_fingerprint')!=self.fingerprint or sample.get('fence_owned') is not True):
            raise InstallConflict('原数据库安装、native代次或准入身份已变化。')
        allowed_fence=allowed_media_fences(record['phase'],self.identity)
        volume=sample.get('volume')
        if (not isinstance(volume,dict) or volume.get('root_path')!='/var/lib/conversations/media'
                or (volume.get('device'),volume.get('inode'))!=(expected['device'],expected['inode'])
                or volume.get('maintenance_id') not in allowed_fence):raise InstallConflict('原数据库媒体卷或维护栅栏已变化。')
        if index<started and sample.get('no_claimed') is not True:
            raise InstallConflict('存在已领取的外发任务；原现场保留，不能用附件恢复擅自收尾它。')
        if index>=PHASES.index('database_done') and index<started and sample.get('no_writers') is not True:
            raise InstallConflict('原DB附件writer尚未完成核对。')
        if index<started and not self.scene['running'] and app['State']['Running']:
            raise InstallConflict('原先关闭的应用已被外部开启。')

    def verify_restored(self):
        self.check()
        app=self.app.inspect(self.environment)
        if app['State']['Running'] is not self.scene['running']:
            raise InstallConflict('原应用尚未按原on-off状态恢复。')
        if self.scene['running'] and self.service.health(container_id=self.version.container_id)!={
                'status':'ready','instance_id':self.version.business_instance_id,'release_digest':self.version.release_digest}:
            raise InstallConflict('原应用尚未恢复健康。')

    def run(self,*,retry_failed=False):
        while True:
            self.check();phase=self.phase();record=self.journal.record(self.identity)
            if phase=='controls_stopped':self.advance('app_stop_intent')
            elif phase=='app_stop_intent':
                app=self.app.inspect(self.environment)
                no_other_media_writers(self.service,self.context.paths['media'],frozenset({self.version.container_id}))
                if app['State']['Running']:
                    if not self.scene['running']:raise InstallConflict('原先关闭的应用已被外部开启。')
                    self.app.stop_existing(self.environment,self.version.container_id,check_current=self.check,before_stop=lambda _:self.check())
                receipt=self.app.observe_stop(self.environment,self.version.container_id)
                self.advance('app_stopped',{'stop_receipt':receipt})
            elif phase=='app_stopped':self.advance('fence_intent')
            elif phase=='fence_intent':
                self.jobs.run('begin',retry_failed=retry_failed);retry_failed=False;self.advance('fenced')
            elif phase=='fenced':self.advance('files_intent')
            elif phase=='files_intent':
                no_other_media_writers(self.service,self.context.paths['media'],frozenset())
                media=self.scene['media']
                with OfflineMediaVolume(media['path'],device=media['device'],inode=int(media['inode'])) as volume:
                    outcomes=volume.reconcile_manifest(record['evidence']['fence_manifest'],uid=10001,gid=10001)
                self.check();self.advance('files_done',{'file_results':outcomes})
            elif phase=='files_done':self.advance('database_intent')
            elif phase=='database_intent':
                self.jobs.run('apply',items=record['evidence']['file_results'],retry_failed=retry_failed)
                retry_failed=False;self.advance('database_done')
            elif phase=='database_done':self.advance('finish_intent')
            elif phase=='finish_intent':
                self.jobs.run('finish',retry_failed=retry_failed);retry_failed=False;self.advance('media_finished')
            elif phase=='media_finished':self.jobs.cleanup();self.advance('app_start_intent')
            elif phase=='app_start_intent':
                app=self.app.inspect(self.environment)
                if self.scene['running']:
                    if app['State']['Status']=='exited':self.check();self.service._run(['start',self.version.container_id])
                    elif app['State']['Status']!='running':raise InstallConflict('原应用启动结果未知。')
                    health=self.service.health(container_id=self.version.container_id)
                    if health!={'status':'ready','instance_id':self.version.business_instance_id,'release_digest':self.version.release_digest}:
                        raise InstallConflict('原应用尚未恢复健康。')
                elif app['State']['Status']!='exited':raise InstallConflict('原先关闭的应用状态已变化。')
                self.advance('app_restored',{'start_receipt':{'container_id':self.version.container_id,'running':self.scene['running']}})
            elif phase=='app_restored':self.advance('controls_start_intent');return
            elif phase in ('controls_start_intent','controls_restored'):return
            else:raise InstallConflict('原恢复阶段未知，未跳过执行。')


def execute(config,identity,*,expected_epoch=None,retry_failed=False):
    agent,queue,journal=_loaded(config);record=journal.record(identity)
    if record['state']=='succeeded':return record
    own=process_identity(os.getpid())
    if record['state']=='queued':
        if expected_epoch is not None:raise InstallConflict('新操作不能冒充旧执行代次。')
        token=journal.claim(identity,own)
    else:
        token=journal.resume(identity,expected_epoch,own,owner_dead=owner_is_dead)
    units=SystemdUnits();original=record['scene']['control_units']
    try:
        phase=journal.record(identity)['phase']
        stop_controls(units,original)
        if phase=='controls_stop_intent':journal.advance(identity,token,'controls_stopped')
        with AgentLease(agent.store.root),agent.coordinator.exclusive_operation() as permit:
            _wait_original_helpers(journal,identity,DockerControl())
            recovery=RootMediaRecovery(agent,queue,journal,identity,token,permit)
            recovery.run(retry_failed=retry_failed);recovery.verify_restored()
        # Do not hold AgentLease when starting its original owner.
        phase=journal.record(identity)['phase']
        if phase=='controls_start_intent':
            restore_controls(units,original)
            journal.advance(identity,token,'controls_restored',{'control_receipt':{'original_units_restored':True}})
        if journal.record(identity)['phase']=='controls_restored':journal.advance(identity,token,'complete')
        return journal.record(identity)
    except Exception:
        current=journal.record(identity)
        if current['state']=='running':journal.block(identity,token,'offline_recovery_inspection_required')
        # Preserve the exact paused application/fence after any unknown effect.
        # Control status can return, but cannot consume another deployment task
        # while the original media maintenance row remains unresolved.
        restore_controls(units,original)
        raise


def main(argv=None):
    parser=argparse.ArgumentParser(description='Root离线附件原任务恢复；不操作渠道开关或任意客户资料。')
    parser.add_argument('--agent-config',required=True,type=Path)
    commands=parser.add_subparsers(dest='action',required=True)
    commands.add_parser('verify-tools')
    new=commands.add_parser('prepare');new.add_argument('--media-root',required=True,type=Path);new.add_argument('--request-key',required=True)
    for name in ('run','resume','inspect'):
        command=commands.add_parser(name);command.add_argument('operation')
        if name=='resume':command.add_argument('--epoch',required=True,type=int);command.add_argument('--retry-failed',action='store_true')
    args=parser.parse_args(argv)
    if args.action=='verify-tools':
        _host_view();_,_,digest=_helpers()
        print(json.dumps({'signed_tools_verified':True,'helper_digest':digest}));return
    if args.action=='prepare':result=prepare(args.agent_config,args.media_root,args.request_key)
    elif args.action=='inspect':_,_,journal=_loaded(args.agent_config);result=journal.record(args.operation)
    else:result=execute(args.agent_config,args.operation,expected_epoch=getattr(args,'epoch',None),retry_failed=getattr(args,'retry_failed',False))
    # Public CLI output deliberately omits private contracts/paths, customer
    # IDs, environment, Root claim token and helper output contents.
    print(json.dumps({key:result[key] for key in ('id','state','phase','epoch','error_code')}))


if __name__=='__main__':main()
