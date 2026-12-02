"""Read-only owned management-job inventory, never an approval to resume SQL.

An empty list says nothing about DB locks or other instance resources; the
recovery coordinator must reconcile those separately before queuing work.
No provider environment, stdin, logs or customer contents are returned.
"""
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat
import uuid
from .docker_service import DockerService,DockerServiceError,management_commands
from .environment_snapshot import check_environment
from .execution_resources import directory_identity


def management_jobs(service,*,retained_container_ids=()):
    if not isinstance(service,DockerService):raise ValueError('需要明确的受控服务执行器。')
    if (not isinstance(retained_container_ids,tuple) or len(retained_container_ids)>256
            or len(set(retained_container_ids))!=len(retained_container_ids)
            or any(not isinstance(value,str) or not re.fullmatch('[a-f0-9]{64}',value) for value in retained_container_ids)):
        raise ValueError('保留代次任务需要明确有界的认证CID。')
    service.release.revalidate()
    service._validate_network()
    service._validate_image()
    allowed=management_commands(service.release)
    result=service._run(['ps','--all','--quiet','--no-trunc','--filter',
        'label=siteos.conversations.instance='+service.deployment_id,'--filter','name=^/siteos-cv-job-'])
    if len(result.stdout)>65536:raise DockerServiceError('遗留管理任务清单超出限制。')
    try:identities=result.stdout.decode('ascii').split()
    except UnicodeError:raise DockerServiceError('遗留管理任务清单无效。') from None
    if (len(identities)>128 or len(set(identities))!=len(identities)
            or any(not re.fullmatch('[a-f0-9]{64}',value) for value in identities)):
        raise DockerServiceError('遗留管理任务标识无效或过多。')
    rows=[]
    for identity in sorted(identities):
        # Published/native jobs have different approved images and mounts.
        # Their full contracts belong to the current-generation inventory;
        # this returns only original-install jobs, not a complete live proof.
        if identity in retained_container_ids:continue
        row=service._inspect(identity)
        if not row:raise DockerServiceError('核对期间管理任务发生变化，请重新检查。')
        name=row.get('Name','').removeprefix('/')
        if row.get('Id')!=identity or not re.fullmatch('siteos-cv-job-[a-f0-9]{24}',name):
            raise DockerServiceError('遗留任务身份与清单不一致。')
        service._owned(row,name)
        permitted=set()
        if service.image_contract is None:permitted.add(('bind',str(service.release.root),'/srv/conversations',False))
        if service.media_root is not None:permitted.add(('bind',str(service.media_root),'/var/lib/conversations/media',True))
        if service.temporary_root is not None:permitted.add(('bind',str(service.temporary_root),'/var/lib/conversations/temporary',True))
        seen=[];destinations=set()
        for mount in row.get('Mounts',[]):
            destination=mount.get('Destination')
            if destination in destinations:raise DockerServiceError('管理任务包含重复挂载。')
            destinations.add(destination)
            if mount.get('Type')=='tmpfs' and destination=='/tmp':continue
            mount_identity=(mount.get('Type'),mount.get('Source'),destination,mount.get('RW'))
            if mount_identity not in permitted:raise DockerServiceError('管理任务包含未经批准的挂载。')
            seen.append(mount_identity)
        if set(seen)!=permitted or len(seen)!=len(permitted):
            raise DockerServiceError('管理任务的程序或附件挂载不完整。')
        config=row.get('Config',{});host=row.get('HostConfig',{});state=row.get('State',{})
        command=config.get('Cmd')
        if (config.get('User')!='10001:10001' or config.get('Entrypoint')!=[service.python]
                or not isinstance(command,list) or command[:2]!=['-B','/srv/conversations/manage.py']
                or tuple(command[2:]) not in allowed
                or host.get('ReadonlyRootfs') is not True or host.get('Privileged') is not False
                or host.get('CapAdd') not in (None,[]) or host.get('CapDrop')!=['ALL']
                or host.get('SecurityOpt') not in (['no-new-privileges'],['no-new-privileges:true'])):
            raise DockerServiceError('遗留管理任务的命令或隔离配置不属于当前安装。')
        status=state.get('Status');pid=state.get('Pid');running=state.get('Running');exit_code=state.get('ExitCode')
        if (status not in ('created','running','paused','restarting','removing','exited','dead')
                or type(pid) is not int or pid<0 or type(running) is not bool or type(exit_code) is not int
                or any(not isinstance(state.get(key),str) or len(state[key])>128 for key in ('StartedAt','FinishedAt'))):
            raise DockerServiceError('遗留管理任务的执行状态无法可靠核对。')
        active=status not in ('exited','dead')
        if not active and (running or pid!=0):raise DockerServiceError('遗留管理任务的状态仍不明确。')
        rows.append({'id':identity,'name':name,'image':service.image,'release_digest':service.release.digest,
            'command':command[2:],'status':status,'active':active,'pid':pid,'exit_code':exit_code,
            'started_at':state['StartedAt'],'finished_at':state['FinishedAt']})
    return rows


class RecoveryResourceError(ValueError):
    pass


def _read_file(path,limit):
    """Bounded no-follow reads; never return file contents in public reports."""
    descriptor=os.open(path,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0))
    with os.fdopen(descriptor,'rb') as stream:
        identity=os.fstat(stream.fileno())
        if not stat.S_ISREG(identity.st_mode) or identity.st_size>limit:
            raise RecoveryResourceError('部署归属文件无效或超出限制。')
        body=stream.read(limit+1)
        if len(body)>limit:raise RecoveryResourceError('部署归属文件超出限制。')
        return body


def _directory(directory,marker,*,child,password=None):
    from .storage import _checked_directory
    if not directory.exists():
        if directory.is_symlink():raise RecoveryResourceError('部署目录不能是链接。')
        return {'status':'absent'}
    _checked_directory(directory)
    marker_path=directory/'owner.json'
    if marker_path.is_symlink() or json.loads(_read_file(marker_path,4096))!=marker:
        raise RecoveryResourceError('已有部署目录不属于原安装。')
    target=_checked_directory(directory/child)
    if password is not None:
        secret=directory/'postgres-password'
        if (secret.is_symlink() or not hmac.compare_digest(_read_file(secret,1024),password.encode())
                or (os.name=='posix' and secret.stat().st_mode&0o077)):
            raise RecoveryResourceError('数据库目录凭据与原安装不一致。')
    identity=target.stat()
    return {'status':'present','path':str(target),'device':identity.st_dev,'inode':identity.st_ino}


def _container_state(row):
    if row is None:return {'status':'absent'}
    state=row['State'];identity=row['Id'];status=state.get('Status')
    if (not isinstance(identity,str) or not re.fullmatch('[a-f0-9]{64}',identity)
            or status not in ('created','running','paused','restarting','removing','exited','dead')
            or type(state.get('Pid')) is not int or state['Pid']<0
            or type(state.get('Running')) is not bool
            or type(state.get('ExitCode')) is not int
            or (status in ('created','exited','dead') and (state['Running'] or state['Pid']!=0))
            or (status in ('running','paused') and (not state['Running'] or state['Pid']==0))):
        raise RecoveryResourceError('部署容器执行状态无法可靠核对。')
    return {'id':identity,'status':status,'running':state['Running'],'pid':state['Pid'],'exit_code':state['ExitCode']}


def _isolated(row,user):
    host=row.get('HostConfig',{})
    if (row.get('Config',{}).get('User')!=user or host.get('ReadonlyRootfs') is not True
            or host.get('Privileged') is not False or host.get('CapAdd') not in (None,[])
            or host.get('CapDrop')!=['ALL']
            or host.get('SecurityOpt') not in (['no-new-privileges'],['no-new-privileges:true'])):
        raise RecoveryResourceError('部署容器的执行身份或隔离配置已经变化。')


def _environment(row,expected):
    values=row.get('Config',{}).get('Env')
    if not isinstance(values,list) or len(values)>256:raise RecoveryResourceError('容器环境无法核对。')
    actual={}
    for item in values:
        if not isinstance(item,str):raise RecoveryResourceError('容器环境格式不明确。')
        key,separator,value=item.partition('=')
        if key.startswith('CONVERSATIONS_'):
            if not separator or key in actual:raise RecoveryResourceError('容器环境包含重复字段。')
            actual[key]=value
    if actual!=expected:raise RecoveryResourceError('容器环境与原安装快照不一致。')


def validate_postgres_mounts(database,row):
    """Fixed data/secret binds and known tmpfs targets, without mutations."""
    mounts=row.get('Mounts')
    if not isinstance(mounts,list) or not 2<=len(mounts)<=4:
        raise RecoveryResourceError('原数据库挂载清单缺失或超出批准范围。')
    expected={('bind',str(database.data),'/var/lib/postgresql',True),
        ('bind',str(database.password_file),'/run/secrets/postgres-password',False)}
    seen=[];destinations=set()
    for mount in mounts:
        if not isinstance(mount,dict) or type(mount.get('RW')) is not bool:
            raise RecoveryResourceError('数据库挂载字段无效。')
        destination=mount.get('Destination')
        if not isinstance(destination,str) or destination in destinations:
            raise RecoveryResourceError('数据库含重复或无效挂载目标。')
        destinations.add(destination)
        if mount.get('Type')=='tmpfs' and destination in ('/tmp','/var/run/postgresql') and mount['RW'] is True:
            continue
        identity=(mount.get('Type'),mount.get('Source'),destination,mount['RW'])
        if identity not in expected:raise RecoveryResourceError('数据库包含未经批准的挂载。')
        seen.append(identity)
    if len(seen)!=2 or set(seen)!=expected:
        raise RecoveryResourceError('数据库存储或秘密挂载不完整。')


def _ledger(backend,operation,expected,*,coordinator=None):
    store=backend.vault.store
    with store._write() as db:exists=db.execute('SELECT 1 FROM operation WHERE id=?',(operation['id'],)).fetchone() is not None
    rows=store.resources(operation['id']) if exists else []
    if exists:
        saved=store.get(operation['id'])
        if saved['plan']!=operation['plan'] or saved['status']!=operation['status'] or saved['epoch']!=operation['epoch']:
            raise RecoveryResourceError('原安装状态在核对期间已变化。')
    latest={}
    for row in rows:
        if row['epoch']>operation.get('epoch',0):raise RecoveryResourceError('资源记录的代次超前，不能接管。')
        contract=row['contract']
        if contract.get('instance_id')!=operation['plan']['instance_id'] or contract.get('release_digest')!=operation['plan']['release_digest']:
            raise RecoveryResourceError('资源台账不属于原安装发行物。')
        latest[row['key']]=row
    from .resource_resolutions import resolved_observations
    resolutions=resolved_observations(store,operation,latest) if exists else {}
    problems=[]
    for kind,key,spec,identity in expected:
        row=latest.get(key)
        observed=resolutions.get(key) if row is not None and row['observed'] is None else row['observed'] if row else None
        identity_matches=observed==identity
        if not identity_matches and row is not None and kind=='directory':
            from .storage_reattachment_state import historical_identity_matches
            root=store.root if spec['target']=='control' else backend.storage.roots[spec['target']]
            identity_matches=historical_identity_matches(coordinator,owner_kind='installation',owner_id=operation['id'],
                contract_hash=hashlib.sha256(json.dumps(row['contract'],sort_keys=True,separators=(',',':')).encode()).hexdigest(),
                role=spec['role'],target=spec['target'],path=str(root/spec['relative']),historical=observed,actual=identity)
        if (row is None or row['kind']!=kind or not identity_matches
                or any(row['contract'].get(name)!=value for name,value in spec.items())):
            problems.append(key)
    unresolved=[key for key,row in latest.items() if row['observed'] is None and key not in resolutions]
    return {'ledger_checked':bool(rows) and not problems and not unresolved,'resource_record_count':len(rows),
            'unconfirmed_resource_keys':sorted(set(problems+unresolved))}


def _managed_snapshot(backend,operation,release,*,allow_running=False,installed=False,bindings=None,extra_container_ids=(),
        retained_container_ids=(),permit=None,coordinator=None):
    from .docker_network import DockerNetwork
    from .docker_pg import DockerPostgres
    from .managed_backend import ManagedServiceBackend
    from .postgres_credentials import postgres_credentials
    from .storage import _checked_directory
    if not isinstance(backend,ManagedServiceBackend):raise RecoveryResourceError('需要明确的受管部署适配器。')
    if coordinator is not None:
        from .coordinator import InstallCoordinator
        if (not isinstance(coordinator,InstallCoordinator) or coordinator.store.path!=backend.vault.store.path
                or coordinator.storage is not backend.storage or coordinator.key!=backend.vault.key):
            raise RecoveryResourceError('历史存储接续不属于原部署控制器。')
    if installed and allow_running:
        raise RecoveryResourceError('已安装检查与恢复执行检查不能混用。')
    if (not isinstance(extra_container_ids, tuple) or len(extra_container_ids) > 1
            or any(not isinstance(v, str) or not re.fullmatch('[a-f0-9]{64}', v) for v in extra_container_ids)
            or (extra_container_ids and not installed)):
        raise RecoveryResourceError('额外维护容器只允许已安装维护适配器的明确核对。')
    if (not isinstance(retained_container_ids,tuple) or len(retained_container_ids)>256
            or len(set(retained_container_ids))!=len(retained_container_ids)
            or any(not isinstance(v,str) or not re.fullmatch('[a-f0-9]{64}',v) for v in retained_container_ids)):
        raise RecoveryResourceError('保留版本资源标识无效或超过限额。')
    if retained_container_ids:
        from .coordinator import OperationPermit
        if (not installed or not isinstance(permit,OperationPermit)
                or permit.coordinator.store.path!=backend.vault.store.path):
            raise RecoveryResourceError('保留版本资源需要原控制器的当前部署互斥。')
        permit.check(backend.vault.store)
    if allow_running:
        from .execution_resources import ExecutionResources
        context=backend.execution
        if (not isinstance(context,ExecutionResources) or context.operation_id!=operation['id']
                or context.epoch!=operation.get('epoch')
                or not backend.vault.store.execution_current(context.operation_id,context.token,context.epoch)):
            raise RecoveryResourceError('运行中的恢复核对缺少当前领取身份。')
    operation_id=str(uuid.UUID(operation['id']))
    plan=operation['plan'];instance=plan['instance_id']
    expected_status = 'succeeded' if installed else 'running' if allow_running else 'needs_recovery'
    if (operation_id!=operation['id'] or operation.get('status')!=expected_status
            or plan.get('database_mode')!='managed' or plan.get('release_digest')!=release.digest
            or instance!=backend.storage.target_instance):
        raise RecoveryResourceError('原任务、发行物或恢复状态不匹配。')
    release.revalidate()
    targets=plan['storage']
    if set(targets) not in ({'program','database','media','backup'}, {'program','database','media','temporary','backup'}):
        raise RecoveryResourceError('原任务的存储选择不完整。')
    roots={}
    for target in sorted(set(targets.values())):
        row=backend.storage.discover(target)
        observed={'device':row.device,'inode':row.inode,'mount_id':row.mount_id}
        from .storage_reattachment_state import historical_identity_matches
        if not historical_identity_matches(coordinator,owner_kind='installation',owner_id=operation_id,
                contract_hash=hashlib.sha256(json.dumps(plan,sort_keys=True,separators=(',',':')).encode()).hexdigest(),
                role='source',target=target,path=str(backend.storage.roots[target]),
                historical=plan['storage_identity'].get(target),actual=observed):
            raise RecoveryResourceError('存储根与原任务不一致，不能直接恢复或重写旧计划。')
        roots[target]=observed
    installation=backend.vault.get('managed:'+instance)
    if (not installation or installation.get('operation_id')!=operation_id
            or installation.get('network_policy')!=backend.network_policy):
        raise RecoveryResourceError('缺少原安装归属或网络策略不匹配，不会生成替代秘密。')
    owner=installation['owner_id']
    marker_key=hmac.digest(backend.vault.key,('managed-provision:'+instance).encode(),'sha256')
    class ExistingSecrets:
        key=marker_key
        def get_or_create(self,label,factory):
            value=backend.vault.get(label)
            if value is None:raise RecoveryResourceError('原数据库凭据尚未建立，需要另外核对未完成的准备阶段。')
            return value
    values=postgres_credentials(ExistingSecrets(),'managed',operation_id,instance)
    pg_name='siteos-cv-pg-'+hashlib.sha256(instance.encode()).hexdigest()[:24]
    environments=backend.build_environments(operation,release,installation,values,pg_name)
    for phase,environment in zip(('common','runtime','migration'),environments):
        check_environment(backend.vault,operation_id,phase,environment)
    network_options={};network_status={'kind':'pg-namespace'}
    if backend.network_policy is not None:
        network=DockerNetwork(instance_id=instance,owner_id=owner,runner=backend.runner)
        binding=backend.vault.get('network:'+instance)
        if not binding or binding.get('name')!=network.name:
            raise RecoveryResourceError('缺少原实例网络身份，不会创建替代网络。')
        network.validate(binding['id'])
        network_options={'network':network.name,'network_id':binding['id']}
        network_status={'kind':'bridge-loopback','id':binding['id'],'name':network.name}
    database=DockerPostgres(root=backend.storage.roots[targets['database']],instance_id=instance,
        owner_id=owner,image=backend.images[0],uid=backend.pg_identity[0],gid=backend.pg_identity[1],
        password=installation['postgres_password'],expected_root_identity=roots[targets['database']],
        extra_labels=backend.extra_labels,runner=backend.runner,**network_options)
    pg_directory=_directory(database.directory,{'instance_id':instance,'owner_id':owner,'image':database.image},
        child='postgres',password=installation['postgres_password'])
    suffix=hashlib.sha256(instance.encode()).hexdigest()[:24]
    media_directory=_directory(backend.storage.roots[targets['media']]/('siteos-cv-media-'+suffix),
        {'instance_id':instance,'owner_id':owner},child='data')
    temporary_directory = None
    if 'temporary' in targets:
        temporary_directory = _directory(backend.storage.roots[targets['temporary']]/('siteos-cv-temporary-'+suffix),
            {'instance_id':instance,'owner_id':owner,'purpose':'temporary'},child='data')
        if temporary_directory['status']!='present':
            raise RecoveryResourceError('原临时文件目录尚未完整准备，不能回退到系统临时目录继续。')
    service_control=backend.control_root/('service-'+suffix)
    if service_control.exists():_checked_directory(service_control)
    elif service_control.is_symlink():raise RecoveryResourceError('部署控制路径不能是链接。')
    service=DockerService(release=release,instance_id=instance,owner_id=owner,image=backend.images[1],
        control_root=service_control if service_control.exists() else backend.control_root,
        network=network_options.get('network','container:'+database.name),python=backend.python,
        extra_labels=backend.extra_labels,runner=backend.runner,image_contract=backend.image_contract,
        media_root=Path(media_directory['path']) if media_directory['status']=='present' else None,
        temporary_root=(Path(temporary_directory['path']) if temporary_directory and temporary_directory['status']=='present' else None),
        **({'network_id':network_options['network_id'],'loopback_port':backend.network_policy['port']}
            if backend.network_policy else {}))
    pg_row=database._inspect()
    if pg_row:
        if pg_directory['status']!='present':raise RecoveryResourceError('数据库容器缺少原归属目录。')
        database._owned(pg_row);_isolated(pg_row,f'{database.uid}:{database.gid}')
        validate_postgres_mounts(database,pg_row)
    app_row=service._inspect()
    if app_row:
        if media_directory['status']!='present':raise RecoveryResourceError('服务容器缺少原附件目录。')
        service._owned(app_row);_isolated(app_row,'10001:10001')
        _environment(app_row,environments[1])
        permitted={('bind',media_directory['path'],'/var/lib/conversations/media',True)}
        if temporary_directory is not None:
            if temporary_directory['status']!='present':raise RecoveryResourceError('服务容器缺少原临时文件目录。')
            permitted.add(('bind',temporary_directory['path'],'/var/lib/conversations/temporary',True))
        if service.image_contract is None:
            permitted.add(('bind',str(release.root),'/srv/conversations',False))
        seen=[]
        for mount in app_row.get('Mounts',[]):
            if mount.get('Type')=='tmpfs' and mount.get('Destination')=='/tmp':continue
            identity=(mount.get('Type'),mount.get('Source'),mount.get('Destination'),mount.get('RW'))
            if identity not in permitted:raise RecoveryResourceError('服务包含未经批准的挂载。')
            seen.append(identity)
        if len(seen)!=len(permitted) or set(seen)!=permitted:
            raise RecoveryResourceError('服务的程序或附件挂载不完整。')
    jobs=management_jobs(service,**({'retained_container_ids':retained_container_ids} if retained_container_ids else {}))
    for job in jobs:
        actual=service._inspect(job['id'])
        if actual is None:raise RecoveryResourceError('管理任务在环境核对期间发生变化。')
        service._owned(actual,job['name'])
        _environment(actual,environments[0] if job['command']==['provision_database'] else environments[2])
    # Include stopped containers too. Name-filtered jobs and network members
    # alone cannot detect an orphan/foreign instance-labelled resource.
    listing=service._run(['ps','--all','--quiet','--no-trunc','--filter','label=siteos.conversations.instance='+instance])
    if len(listing.stdout)>65536:raise RecoveryResourceError('实例资源清单超出限制。')
    identifiers=listing.stdout.decode('ascii').split()
    expected={row['id'] for row in jobs}
    expected.update(row['Id'] for row in (pg_row,app_row) if row)
    expected.update(extra_container_ids)
    expected.update(retained_container_ids)
    if len(identifiers)!=len(set(identifiers)) or set(identifiers)!=expected:
        raise RecoveryResourceError('实例仍有未核对或已变化的容器，不会接管。')
    journal_expected=[]
    for role,row,image in (('postgres',pg_row,database.image),('service',app_row,service.image)):
        if row:
            name=row['Name'].removeprefix('/')
            journal_expected.append(('container',name,{'role':role,'name':name,'image':image,'owner_id':owner}, {'id':row['Id']}))
    if backend.network_policy is not None:
        journal_expected.append(('network',network.name,{'name':network.name,'owner_id':owner},{'id':binding['id']}))
    directories=(('postgres',database.directory,targets['database']),('media',backend.storage.roots[targets['media']]/('siteos-cv-media-'+suffix),targets['media']),('control',service_control,'control'))
    if 'temporary' in targets:
        directories += (('temporary',backend.storage.roots[targets['temporary']]/('siteos-cv-temporary-'+suffix),targets['temporary']),)
    for role,path,target in directories:
        if path.exists():journal_expected.append(('directory','directory-'+role,{'role':role,'target':target,'relative':path.name},directory_identity(path)))
    for job in jobs:
        journal_expected.append(('container',job['name'],{'role':'management','name':job['name'],'image':service.image,
            'owner_id':owner,'command':job['command']},{'id':job['id']}))
    ledger=_ledger(backend,operation,journal_expected,coordinator=coordinator)
    if bindings is not None:
        bindings.update(database=database,service=service,environments=environments,installation=installation,values=values,
                        control_present=service_control.exists(),network=network if backend.network_policy else None)
    return {'operation_id':operation_id,'instance_id':instance,'release_digest':release.digest,
        'storage_identity':roots,'network':network_status,'jobs':jobs,
        'database':{'name':values['database'],'migrator':values['migrator'],'runtime':values['runtime'],
                    'container':_container_state(pg_row),'directory':pg_directory},
        'application':{'container':_container_state(app_row),'media':media_directory,
                       **({'temporary':temporary_directory} if temporary_directory is not None else {})},
        'database_ownership_checked':False,'environment_checked':True,'recovery_authorized':False,**ledger}


def managed_snapshot(backend,operation,release):
    """Two matching read-only observations, not a lease, SQL fence or approval."""
    try:
        first=_managed_snapshot(backend,operation,release)
        second=_managed_snapshot(backend,operation,release)
        if first!=second:raise RecoveryResourceError('核对期间部署资源发生变化，请重新检查。')
        digest=hashlib.sha256(json.dumps(first,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
        return {**first,'fingerprint':digest}
    except RecoveryResourceError:raise
    except (OSError,ValueError,KeyError,TypeError,AttributeError,RuntimeError):
        raise RecoveryResourceError('部署资源核对未通过；未更改资源或输出秘密。') from None


def load_recovery_components(backend,operation,release):
    """Private checked adapters, without provisioning/starting or public secrets.

    A claimed resume reuses the current execution identity. Pre-confirmation
    inspection still requires its caller's OS lease and coordinator permit.
    """
    first={};second={};active=operation.get('status')=='running'
    one=_managed_snapshot(backend,operation,release,allow_running=active,bindings=first)
    two=_managed_snapshot(backend,operation,release,allow_running=active,bindings=second)
    if (one!=two or not two['ledger_checked'] or any(row['active'] for row in two['jobs'])
            or two['database']['container']['status'] not in ('exited','running')
            or two['application']['container']['status'] not in ('absent','exited')
            or not second['control_present'] or two['application']['media']['status']!='present'):
        raise RecoveryResourceError('原资源未完整核对或仍有运行任务；不准备或替换资源。')
    second['service'].execution=backend.execution
    return two,second


def load_installed_components(backend, operation, release, *, extra_container_ids=(),retained_container_ids=(),permit=None,coordinator=None):
    """Read-only installed admission, preserving the real saved operation state."""
    if operation.get('status') != 'succeeded':
        raise RecoveryResourceError('只有原成功安装可进入备份核对。')
    first, second = {}, {}
    # A caller reconciling an existing maintenance job must separately verify
    # that exact container's full contract before claiming or starting it.
    one = _managed_snapshot(backend, operation, release, installed=True, bindings=first, extra_container_ids=extra_container_ids,
        retained_container_ids=retained_container_ids,permit=permit,coordinator=coordinator)
    two = _managed_snapshot(backend, operation, release, installed=True, bindings=second, extra_container_ids=extra_container_ids,
        retained_container_ids=retained_container_ids,permit=permit,coordinator=coordinator)
    if (one != two or not two['ledger_checked'] or any(row['active'] for row in two['jobs'])
            or two['database']['container']['status'] != 'running'
            or two['application']['container']['status'] not in ('running', 'exited')
            or not second['control_present'] or two['application']['media']['status'] != 'present'):
        raise RecoveryResourceError('已安装资源、原台账或数据库未完整核对；未启动或修改资源。')
    return two, second
