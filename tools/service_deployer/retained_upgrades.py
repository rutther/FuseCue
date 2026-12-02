"""Read authenticated published resource contracts without reviving a worker.

Historical backup roots come from the original authenticated capacity plan,
not the latest backup policy. No create/start/stop/claim or credential factory
is reachable from this module. Unknown resources remain inventory failures.
"""
from dataclasses import dataclass,field,replace
import hashlib
import hmac
import json
import os
from pathlib import Path
import stat
from types import MappingProxyType

from .application_upgrades import ApplicationUpgradeRequests,authenticated_upgrade_step
from .application_versions import ApplicationVersion,ApplicationVersions,_digest as _is_digest
from .backup_archive import HEADER_LIMIT,_digest
from .backup_job import BackupJob
from .control_files import file_bytes
from .current_restored_application import RetainedDeploymentComponents,current_environments
from .execution_resources import directory_identity
from .local_application import LocalApplication
from .managed_application_upgrade import ManagedApplicationUpgrade
from .restore_targets import _trusted_root
from .restore_completion import _signature
from .secrets_store import DeploymentSecrets
from .state import InstallConflict
from .storage import _checked_directory
from .upgrade_backup import read_backup_receipt
from .upgrade_catalog import parse_approval
from .upgrade_job import UpgradeJob
from .business_maintenance_job import BusinessMaintenanceJob
from .business_maintenance import parse_business_state
from .published_business_steps import business_step,published_business_records,original_business_states
from . import retained_business_inspections as business_queries


class _Records:
    """Share exact queue authentication, with no schema setup or queue methods."""
    _mac=ApplicationUpgradeRequests._mac
    _input_hash=ApplicationUpgradeRequests._input_hash
    _authenticated=ApplicationUpgradeRequests._authenticated
    _capacity_document=ApplicationUpgradeRequests._capacity_document
    _maintenance_pending=ApplicationUpgradeRequests._maintenance_pending
    _public=ApplicationUpgradeRequests._public

    def __init__(self,coordinator,catalog):
        self.coordinator,self.store,self.catalog=coordinator,coordinator.store,catalog
        self.versions=ApplicationVersions(coordinator,readonly=True)


class _InspectionRecords:
    def __init__(self,reader):self.queue=reader

    def _mac(self,purpose,value):
        from .upgrade_native_inspection import UpgradeNativeInspection
        return UpgradeNativeInspection._mac(self,purpose,value)

    def _authenticated(self,raw):
        from .upgrade_native_inspection import UpgradeNativeInspection
        return UpgradeNativeInspection._authenticated(self,raw)


def _retirement(parser,retired,row):
    if retired is None:return None
    audit=json.loads(retired['document'])
    if (not hmac.compare_digest(retired['authentication'],parser._mac(b'retirement',{'document':retired['document']}))
            or audit.get('input')!=row['authentication'] or audit.get('inspection_id')!=row['id']):
        raise InstallConflict('历史核对子任务处置无法认证。')
    return audit


def _snapshot(reader,deployment):
    """Freeze all retained evidence; reread it after the full physical scan."""
    versions=ApplicationVersions(reader.coordinator,readonly=True)
    with reader.store._write() as db:
        history,transitions=versions._history(db,deployment)
        if len(history)>256:raise InstallConflict('保留版本过多，需要先完成有界历史维护。')
        records=[]
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        from .compensated_versions import records as compensation_records
        bridges=compensation_records(versions,db,deployment)
        for item in history[1:]:
            version=ApplicationVersion(**item['version'])
            if version.generation_id in bridges:
                from .retained_compensations import read_history
                records.append(read_history(reader,db,version))
                continue
            parent=reader._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',
                [version.generation_id]).fetchone())
            names={r[0] for r in db.execute('SELECT step FROM application_upgrade_step WHERE request_id=?',[parent['id']])}
            expected={'backup','old_application','database','new_application'}
            if names&{'business_close','business_pause'}:
                expected|={'business_close','business_pause'}
                expected|={name for name in names if business_step(name) is not None}
            if names!=expected:
                raise InstallConflict('已发布原任务缺少完整步骤或含未知资源意图。')
            steps={name:authenticated_upgrade_step(reader,db,parent,name) for name in sorted(names)}
            published_business_records(reader,db,parent)
            labels=(['restore-env:'+version.restore_id] if version.restore_id is not None else
                ['environment:'+version.installation_id+':'+role for role in ('runtime','migration')])
            labels.append('application-upgrade-env:'+parent['id'])
            secrets=[dict(r) for r in db.execute('SELECT label,hex(sealed) AS sealed FROM deployment_secret WHERE label IN ('+
                ','.join('?' for _ in labels)+') ORDER BY label',labels)]
            inspections=[]
            if 'application_upgrade_native_inspection' in tables:
                inspections=[dict(r) for r in db.execute('SELECT * FROM application_upgrade_native_inspection WHERE upgrade_id=? ORDER BY id',[parent['id']])]
            if len(inspections)>64:raise InstallConflict('原核对子任务过多，需要先维护。')
            children=[]
            for row in inspections:
                retirement=db.execute('SELECT * FROM application_upgrade_native_inspection_retirement WHERE inspection_id=?',[row['id']]).fetchone()
                recovery=db.execute('SELECT * FROM application_upgrade_recovery WHERE id=?',[row['id']]).fetchone()
                children.append((row,dict(retirement) if retirement else None,dict(recovery) if recovery else None))
            records.append((parent,steps,secrets,children,business_queries.history_records(reader,db,parent)))
        from .retained_prepared_aborts import read_history as read_aborts
        records.extend(read_aborts(reader,db,history))
    return history,transitions,records


def retained_resource_ids(coordinator,version):
    """Bounded metadata-only IDs for validating a worker's physical proof.

    This does not replace inspect_retained_upgrades or authorize any IO. It
    prevents a recovery result from omitting or inventing published resources.
    """
    if not isinstance(version,ApplicationVersion):raise ValueError('保留资源需要认证原版本。')
    reader=_Records(coordinator,None);history,transitions,records=_snapshot(reader,version.deployment_id)
    if not history or history[-1]['version']!=json.loads(version.document()):raise InstallConflict('保留资源不是原当前版本。')
    result=[];parser=_InspectionRecords(reader)
    from .retained_compensations import CompensationHistory,resource_ids
    for index,record in enumerate(records,1):
        from .retained_prepared_aborts import PreparedAbortHistory,resource_ids as abort_ids
        if isinstance(record,PreparedAbortHistory):
            result.extend(abort_ids(record));continue
        if isinstance(record,CompensationHistory):
            result.extend(resource_ids(record,ApplicationVersion(**history[index-1]['version'])))
            continue
        parent,steps,secrets,children,business_children=record
        old=history[index-1]['version'];new=history[index]['version']
        expected={'head_fingerprint':history[index]['fingerprint'],'container_id':new['container_id'],
            'release_digest':new['release_digest'],'pg_epoch':new['pg_epoch'],'root_epoch':new['root_epoch']}
        if parent['status']!='succeeded' or reader._public(parent)['result']!=expected:
            raise InstallConflict('保留原任务没有对应的已发布结果。')
        result.extend((old['container_id'],steps['backup']['container_id'],steps['database']['container_id']))
        result.extend(row['container_id'] for name,row in steps.items()
            if name in ('business_close','business_pause') or business_step(name) is not None
            if row['container_id'] is not None)
        result.extend(business_queries.resource_ids(reader,business_children))
        for raw,retired,recovery in children:
            row=parser._authenticated(raw);audit=_retirement(parser,retired,row)
            if row['upgrade_id']!=parent['id'] or row['completion_auth'] is None and audit is None:
                raise InstallConflict('原历史只读任务尚未核对结束。')
            identity=row['container_id'] or (audit or {}).get('observed_container_id')
            if identity is not None:result.append(identity)
    from .application_versions import _digest
    if (len(result)!=len(set(result)) or any(not _digest(identity) for identity in result)
            or version.container_id in result):raise InstallConflict('原历史资源有未知或重复CID。')
    return tuple(sorted(result))


@dataclass(frozen=True)
class RetainedUpgradeObservation:
    states:object
    names:frozenset
    paths:frozenset
    _reader:object=field(repr=False)
    _deployment:str=field(repr=False)
    _snapshot:object=field(repr=False)
    _identities:object=field(repr=False)
    _files:object=field(repr=False)

    def check(self,*,permit):
        if permit.coordinator is not self._reader.coordinator:raise ValueError('历史核对授权不属于该控制器。')
        permit.check(self._reader.store)
        if _snapshot(self._reader,self._deployment)!=self._snapshot:
            raise InstallConflict('完整清单检查期间原版本或认证资源记录变化。')
        from .retained_compensations import CompensationHistory,capacity_check
        for record in self._snapshot[2]:
            if isinstance(record,CompensationHistory):capacity_check(self._reader,record)
            from .retained_prepared_aborts import PreparedAbortHistory,capacity_check as abort_check
            if isinstance(record,PreparedAbortHistory):abort_check(self._reader,record)
        if self._identities!={path:directory_identity(Path(path)) for path in self._identities}:
            raise InstallConflict('完整清单检查期间历史备份根发生变化。')
        for path,(kind,expected,maximum) in self._files.items():
            if kind=='key':actual=hashlib.sha256(_retained_key(Path(path))).hexdigest()
            else:actual=_archive_digest(Path(path),maximum)[1]
            if not hmac.compare_digest(actual,expected):raise InstallConflict('完整清单检查期间历史归档或恢复密钥变化。')


def _archive_digest(path,maximum):
    before=path.lstat()
    if (not stat.S_ISREG(before.st_mode) or before.st_nlink!=1
            or not 0<before.st_size<=maximum+HEADER_LIMIT+64):
        raise InstallConflict('历史归档不是限额内独占普通文件。')
    with path.open('rb') as stream:
        if _signature(os.fstat(stream.fileno()))!=_signature(before):
            raise InstallConflict('打开期间历史归档发生变化。')
        result=_digest(stream,maximum+HEADER_LIMIT+64)
    if _signature(path.lstat())!=_signature(before):raise InstallConflict('读取期间历史归档发生变化。')
    return result


def _retained_key(path):
    # The fixed backup child runs as UID10001. Its retained read-only key is
    # deliberately not owned by the root policy-key owner (see prepare()).
    _trusted_root(path.parent);_checked_directory(path.parent)
    before=path.lstat();parent=path.parent.stat()
    if (not stat.S_ISREG(before.st_mode) or before.st_nlink!=1 or before.st_size!=32
            or (os.name=='posix' and (before.st_uid!=10001 or stat.S_IMODE(before.st_mode)!=0o400
                or parent.st_uid!=0 or stat.S_IMODE(parent.st_mode)!=0o700))):
        raise InstallConflict('历史任务密钥不符合原固定备份的只读身份。')
    with path.open('rb') as stream:
        if _signature(os.fstat(stream.fileno()))!=_signature(before):raise InstallConflict('历史密钥打开期间变化。')
        body=stream.read(33)
    if len(body)!=32 or _signature(path.lstat())!=_signature(before):raise InstallConflict('历史密钥读取期间变化。')
    return body


def _state(row,identity,status):
    if (row is None or row.get('Id')!=identity or row['State'].get('Status')!=status
            or row['State'].get('Running') is not (status=='running')):
        raise InstallConflict('保留资源的精确CID或已停止状态不同。')


def _backup_resources(reader,coordinator,version,old,old_service,old_env,parent,steps,previous_hash,identities,files):
    """Same retained archive contract for normal and compensating histories."""
    capacity=reader._capacity_document(parent)
    if capacity is None:raise InstallConflict('历史备份缺少原容量及存储合同。')
    root=capacity['plan']['roots']['backup'];backup_root=Path(root['path'])
    _trusted_root(backup_root);_checked_directory(backup_root)
    from .storage_reattachment_state import historical_identity_matches
    if root.get('path')!=str(backup_root) or not historical_identity_matches(coordinator,owner_kind='backup',
            owner_id=parent['id'],contract_hash=hashlib.sha256(json.dumps(capacity['plan'],sort_keys=True,separators=(',',':')).encode()).hexdigest(),
            role='backup',target='backup',path=str(backup_root),deployment_id=version.deployment_id,
            historical={k:root[k] for k in ('device','inode','mount_id')},actual=directory_identity(backup_root)):
        raise InstallConflict('历史备份磁盘根已被替换。')
    identities[str(backup_root)]=directory_identity(backup_root)
    data=backup_root/('siteos-cv-upgrade-backup-'+hashlib.sha256(version.deployment_id.encode()).hexdigest()[:24])/'data'
    key_file=coordinator.store.root/('upgrade-backup-'+parent['id'])/'recovery.key'
    key=_retained_key(key_file)
    backup=steps['backup'];contract=backup['contract'];proof=backup['result'];maximum=contract['max_bytes']
    if (type(maximum) is not int or not 1024**2<=maximum<=1024**4 or proof is None
            or contract!={'name':'siteos-cv-backup-'+parent['id'].replace('-','')[:24],
                'image_id':old.image_id,'release_digest':old.release_digest,'head_fingerprint':previous_hash,
                'max_bytes':maximum,'storage_hash':contract['storage_hash'],'capacity_hash':capacity['capacity_hash']}
            or any(proof[k]!=v for k,v in {'request_id':parent['id'],'deployment_id':version.deployment_id,
                'instance_id':old.business_instance_id,'release_digest':old.release_digest,
                'head_fingerprint':previous_hash,'native_epoch':old.pg_epoch}.items())):
        raise InstallConflict('历史备份不属于原版本和存储准入。')
    job=BackupJob(old_service,data,key_file,parent['id'],backup['contract_hash'],maximum)
    job.environment=dict(old_env['migration']);_state(job.inspected(),backup['container_id'],'exited')
    receipt=read_backup_receipt(data,parent['id'],old,key,maximum)
    if receipt['id']!=proof['service_operation_id']:raise InstallConflict('历史备份原生回执不同。')
    archive=data/receipt['id']/'backup.scb';size,digest=_archive_digest(archive,maximum)
    if (size,digest)!=(proof['archive_bytes'],proof['archive_sha256']):raise InstallConflict('历史归档已变化。')
    files[str(archive)]=('archive',digest,maximum)
    files[str(key_file)]=('key',hashlib.sha256(key).hexdigest(),32)
    return job,data,key_file


def _inspection_resources(reader,children,parent,step,driver,transition,environment):
    """Read finished/explicitly retired probe contracts; never run a new probe."""
    from .upgrade_native_inspection import UpgradeNativeInspection
    from .upgrade_recovery import UpgradeRecoveryRequests
    from .release import NATIVE_STATE_INSPECTION_CAPABILITY
    class Recoveries:
        _hash=UpgradeRecoveryRequests._hash
        _authenticated=UpgradeRecoveryRequests._authenticated
        def __init__(self):self.queue=reader
    parser=_InspectionRecords(reader);states={};names=set();committed=[]
    for raw,retired,recovery in children:
        row=parser._authenticated(raw);value=row['input']
        authorized=Recoveries()._authenticated(recovery)
        if (value['upgrade_id']!=parent['id'] or value['upgrade_hash']!=parent['input_hash']
                or value['original_step_hash']!=step['contract_hash'] or value['original_container_id']!=step['container_id']
                or value['transition_hash']!=hashlib.sha256(transition.document()).hexdigest()
                or value['image_id']!=driver.image or value['environment_hash']!=parser._mac(b'environment',environment)
                or value['recovery_hash']!=authorized['input_hash'] or authorized['upgrade_id']!=parent['id']
                or value['recovery_epoch']>authorized['epoch']):
            raise InstallConflict('历史核对子任务未绑定原转换及原授权。')
        audit=_retirement(parser,retired,row)
        if row['completion_auth'] is None and audit is None:raise InstallConflict('历史核对子任务尚未结束。')
        state=NATIVE_STATE_INSPECTION_CAPABILITY in driver.release.capabilities
        job=UpgradeJob(driver,transition,inspect=True,inspection_id=row['id'],**({'inspect_state':True} if state else {}))
        job.environment=dict(environment)
        if job.name!=value['job_name']:raise InstallConflict('历史核对子任务名称不同。')
        identity=row['container_id'] or (audit or {}).get('observed_container_id')
        with reader.coordinator.capacity._write() as db:
            claim=db.execute('SELECT * FROM capacity_claim WHERE operation_id=?',[row['id']]).fetchone()
        if claim is not None and (claim['state']!='finished' or claim['cursor']!=4
                or claim['instance_id']!=parent['deployment_id'] or claim['epoch']!=value['recovery_epoch']
                or json.loads(claim['plan'])!=value['plan'] or hashlib.sha256(claim['plan'].encode()).hexdigest()!=claim['fingerprint']):
            raise InstallConflict('历史核对子任务容量未闭合。')
        if identity is None:
            if job._inspect(job.name) is not None or row['result_doc'] is not None or (claim is not None and (audit or {}).get('kind')!='not_started_no_child'):
                raise InstallConflict('历史未执行核对与现场不同。')
            continue
        if claim is None:raise InstallConflict('历史只读资源缺少原容量记录。')
        actual=UpgradeNativeInspection._inactive(job)
        if actual['Id']!=identity:raise InstallConflict('历史核对子任务CID变化。')
        if row['result_doc'] is not None:
            receipt=job.receipt(json.loads(row['result_doc']))
            if actual['State']['Status']!='exited' or actual['State'].get('ExitCode')!=0:
                raise InstallConflict('历史成功核对的任务不再正常完成。')
            outcome=receipt['observation']['outcome'] if state else 'committed'
            if outcome=='committed':committed.append(receipt['observation']['transition'] if state else receipt['transition'])
        if identity in states:raise InstallConflict('多个历史核对共用了同一CID。')
        states[identity]=(actual['State']['Status'],False);names.add(job.name)
    return states,names,committed


def _business_resources(reader,parent,steps,driver,transition,environment):
    """Physical original switch children, shared by normal/reverse history.

    An unpublished original has no version-history entry. Its authenticated
    transition is supplied explicitly, without inventing a published head.
    """
    selected={name:row for name,row in steps.items()
        if name in ('business_close','business_pause') or business_step(name) is not None}
    if not selected:return {},set()
    with reader.store._write() as db:
        original=original_business_states(reader,db,parent,transition=transition)
    states={};names=set()
    for name,row in selected.items():
        parsed=business_step(name)
        if parsed is None:
            action=name.removeprefix('business_');arguments={'action':action}
        else:
            action,identity=parsed
            arguments={'action':action,**({'attempt_id':identity} if action=='restore' else {'inspection_id':identity})}
        job=BusinessMaintenanceJob(driver,transition,**arguments);job.environment=dict(environment)
        contract={'name':job.name,'image_id':driver.image,'action':action,
            'transition_hash':hashlib.sha256(transition.document()).hexdigest()}
        if parsed is not None:contract['execution_id']=identity
        if row['contract']!=contract:raise InstallConflict('历史业务子任务合同与固定驱动不同。')
        names.add(job.name)
        if row['container_id'] is None:
            if row['result'] is not None or job._inspect(job.name) is not None:
                raise InstallConflict('历史业务子任务创建结果未核对，不能忽略实际容器。')
            continue
        if row['result'] is not None:actual=job.inspected()
        else:
            try:actual=job.inspected(allow_created=True)
            except ValueError:actual=job.inspected_terminal()
        status=actual['State']['Status'];_state(actual,row['container_id'],status)
        if row['result'] is not None:
            value=job.receipt({'maintenance':row['result']})['maintenance']
            expected=(transition.from_release,transition.from_epoch) if parsed is None else (transition.to_release,transition.to_epoch)
            if ((value['release_digest'],value['epoch'])!=expected
                    or any(value[k]!=original['close'][k] for k in ('snapshot_hash','accounts'))):
                raise InstallConflict('历史业务子任务改变了原版本或渠道开关快照。')
        elif parsed is None and (status!='exited' or original[action]['state']!='closed'):
            raise InstallConflict('历史发布缺少原业务关闭或排空后置证明。')
        if row['container_id'] in states:raise InstallConflict('历史业务子任务重复使用CID。')
        states[row['container_id']]=(status,False)
    return states,names


def inspect_retained_upgrades(coordinator,catalog,context,*,permit,business_candidates=None,compensation_business_candidates=None):
    if not isinstance(context,RetainedDeploymentComponents) or permit.coordinator is not coordinator:
        raise ValueError('历史资源核对需要可信恢复部署和同一互斥授权。')
    permit.check(coordinator.store);reader=_Records(coordinator,catalog);version=context.version
    snapshot=_snapshot(reader,version.deployment_id);history,transitions,records=snapshot
    if not history or history[-1]['version']!=json.loads(version.document()):raise InstallConflict('历史资源不属于当前版本。')
    candidates={} if business_candidates is None else dict(business_candidates)
    if len(candidates)>128 or any(business_step(name) is None or not isinstance(identity,str)
            or len(identity)!=64 or any(c not in '0123456789abcdef' for c in identity)
            for name,identity in candidates.items()) or len(set(candidates.values()))!=len(candidates):
        raise ValueError('历史业务发现只能核对有限且明确的原子任务候选。')
    used_candidates=set()
    compensation_candidates={} if compensation_business_candidates is None else dict(compensation_business_candidates)
    from .backup_requests import _identity
    if (len(compensation_candidates)>128 or candidates and compensation_candidates
            or any(not isinstance(key,tuple) or len(key)!=2 or key[1] not in ('restore','inspect')
                or not _is_digest(identity) for key,identity in compensation_candidates.items())
            or len(set(compensation_candidates.values()))!=len(compensation_candidates)):
        raise ValueError('补偿业务发现只能核对有限原写入者的互异CID。')
    for writer,action in compensation_candidates:_identity(writer)
    used_compensation_candidates=set()
    states={};names=set();paths=set();identities={};files={}
    vault=DeploymentSecrets(coordinator.store,coordinator.key)
    if version.restore_id is None:
        from .environment_snapshot import load_environment
        baseline={role:load_environment(vault,version.installation_id,role) for role in ('runtime','migration')}
    else:baseline=vault.get('restore-env:'+version.restore_id)
    from .retained_compensations import CompensationHistory,inspect_history
    for index,record in enumerate(records,1):
        from .retained_prepared_aborts import PreparedAbortHistory,inspect_history as inspect_abort
        if isinstance(record,PreparedAbortHistory):
            extra,extra_names,extra_paths=inspect_abort(reader,coordinator,catalog,context,record,transitions,
                vault,baseline,identities,files)
            if set(states)&set(extra):raise InstallConflict('准备收尾与其他历史重复使用CID。')
            states.update(extra);names.update(extra_names);paths.update(extra_paths);continue
        old=ApplicationVersion(**history[index-1]['version']);new=ApplicationVersion(**history[index]['version'])
        if isinstance(record,CompensationHistory):
            if record.publication['operation_id']==version.generation_id and compensation_candidates:
                business=[]
                for row in record.business_steps:
                    key=(row['writer_id'],row['action'])
                    if key in compensation_candidates:
                        if row['container_id'] is not None or row['result'] is not None:
                            raise InstallConflict('补偿业务候选不能替换已知CID或结果。')
                        row={**row,'container_id':compensation_candidates[key]};used_compensation_candidates.add(key)
                    business.append(row)
                record=replace(record,business_steps=tuple(business))
            extra,extra_names,extra_paths=inspect_history(reader,coordinator,catalog,context,record,old,new,transitions,
                vault,baseline,identities,files)
            if set(states)&set(extra):raise InstallConflict('补偿与其他历史重复使用CID。')
            states.update(extra);names.update(extra_names);paths.update(extra_paths)
            continue
        parent,steps,secrets,children,business_children=record
        steps=dict(steps)
        for name,identity in candidates.items():
            if name not in steps:continue
            original=steps[name]
            if original['container_id'] is not None or original['result'] is not None:
                raise InstallConflict('业务候选不能替换已登记的CID或原结果。')
            steps[name]={**original,'container_id':identity};used_candidates.add(name)
        approval=parse_approval(parent['approval_doc']);transition=transitions[new.generation_id]
        expected={'head_fingerprint':history[index]['fingerprint'],'container_id':new.container_id,
            'release_digest':new.release_digest,'pg_epoch':new.pg_epoch,'root_epoch':new.root_epoch}
        if (parent['status']!='succeeded' or parent['phase']!='complete' or parent['token_hash'] is not None
                or parent['deployment_id']!=version.deployment_id or parent['expected_head']!=history[index-1]['fingerprint']
                or parent['id']!=new.generation_id or reader._public(parent)['result']!=expected
                or catalog.approve(old.release_digest,old.image_id,new.release_digest,mode=transition.mode)!=approval
                or parent['reverts']!=transition.reverts):raise InstallConflict('历史原任务与已发布版本不一致。')
        old_env=current_environments(coordinator,vault,old,baseline,transition=transitions.get(old.generation_id))
        saved=vault.get('application-upgrade-env:'+parent['id'])
        release,runtime=catalog._pair(old.release_digest)
        old_service=ManagedApplicationUpgrade._service(context.service,release,runtime,
            generation=old.generation_id if old.sequence else None)
        driver_release,driver_runtime=catalog.driver(approval)
        driver=ManagedApplicationUpgrade._service(context.service,driver_release,driver_runtime)
        wanted={'runtime':{**old_env['runtime'],'CONVERSATIONS_RELEASE_DIGEST':new.release_digest},
            'migration':{**old_env['migration'],'CONVERSATIONS_RELEASE_DIGEST':driver_release.digest}}
        if saved!=wanted:raise InstallConflict('历史私有环境与原分离角色不同。')
        environment_hash=reader._mac(b'application-upgrade-environment-v1\0',{'environment':saved['runtime']})
        new_service=ManagedApplicationUpgrade._service(context.service,*catalog._pair(new.release_digest),generation=new.generation_id)
        if (steps['old_application']['contract']!={'container_id':old.container_id,'image_id':old.image_id}
                or steps['old_application']['container_id'] is not None
                or steps['old_application']['result']!={'container_id':old.container_id,'stopped':True}
                or steps['new_application']['container_id']!=new.container_id
                or steps['new_application']['contract']!={'name':new_service.name,'image_id':new.image_id,
                    'release_digest':new.release_digest,'generation_id':new.generation_id,'environment_hash':environment_hash}
                or environment_hash!=new.environment_hash):raise InstallConflict('历史应用合同未绑定原前后两个版本。')
        _state(LocalApplication(old_service).inspect(old_env['runtime']),old.container_id,'exited')
        job,data,key_file=_backup_resources(reader,coordinator,version,old,old_service,old_env,parent,steps,
            history[index-1]['fingerprint'],identities,files)
        backup=steps['backup']
        native=steps['database'];conversion=UpgradeJob(driver,transition);conversion.environment=dict(saved['migration'])
        if native['contract']!={'name':conversion.name,'image_id':driver.image,
                'transition_hash':hashlib.sha256(transition.document()).hexdigest()}:raise InstallConflict('历史转换合同不同。')
        auxiliary,aux_names,recovered=_inspection_resources(reader,children,parent,native,driver,transition,saved['migration'])
        business_auxiliary,business_aux_names=business_queries.inspect_resources(reader,business_children,parent,driver,transition,saved['migration'])
        if set(auxiliary)&set(business_auxiliary):raise InstallConflict('历史业务和native查询重复使用CID。')
        auxiliary.update(business_auxiliary);aux_names.update(business_aux_names)
        outcome=native['result']
        if outcome is None:
            if not recovered:raise InstallConflict('历史转换缺少原回执及独立核对证明。')
            outcome=recovered[-1];actual=conversion.inspected_terminal()
        else:actual=conversion.inspected()
        _state(actual,native['container_id'],'exited')
        conversion.receipt({'status':'completed','action':'apply','transition':outcome})
        resources={old.container_id:('exited',False),backup['container_id']:('exited',False),native['container_id']:('exited',False)}
        business_resources,business_names=_business_resources(reader,parent,steps,driver,transition,saved['migration'])
        if set(resources)&set(business_resources):raise InstallConflict('历史业务子任务与其他步骤重复使用CID。')
        resources.update(business_resources)
        if (len(resources)!=3+sum(row['container_id'] is not None for name,row in steps.items()
                if name in ('business_close','business_pause') or business_step(name) is not None)
                or (set(resources)|set(auxiliary))&set(states) or set(resources)&set(auxiliary)):
            raise InstallConflict('历史资源在不同任务之间重复使用CID。')
        states.update(resources);states.update(auxiliary);names.update((old_service.name,job.name,conversion.name));names.update(aux_names)
        names.update(business_names)
        paths.update((str(data),str(key_file)))
    if used_candidates!=set(candidates):raise InstallConflict('业务候选不是当前已认证历史中的原NULL意图。')
    if used_compensation_candidates!=set(compensation_candidates):raise InstallConflict('补偿业务候选不是当前原NULL意图。')
    result=RetainedUpgradeObservation(MappingProxyType(states),frozenset(names),frozenset(paths),reader,
        version.deployment_id,snapshot,identities,files)
    result.check(permit=permit)
    return result
