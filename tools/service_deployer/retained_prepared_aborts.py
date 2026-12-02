"""Readonly retained backup/failed-child inventory for ended preparation."""
from dataclasses import dataclass
import hashlib

from .application_versions import ApplicationVersion
from .business_maintenance_job import BusinessMaintenanceJob
from .current_restored_application import current_environments
from .managed_application_upgrade import ManagedApplicationUpgrade
from .prepared_upgrade_abort import read_prepared_abort
from .state import InstallConflict
from .upgrade_catalog import parse_approval
from .upgrade_contract import ReleaseTransition


@dataclass(frozen=True)
class PreparedAbortHistory:
    document:dict


def has_prepared_aborts(store,deployment):
    with store._write() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='application_upgrade_request'").fetchone():return False
        return db.execute("SELECT 1 FROM application_upgrade_request WHERE deployment_id=? AND status='aborted'",[deployment]).fetchone() is not None


def read_history(reader,db,history):
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'application_upgrade_request' not in tables:return []
    deployment=history[-1]['version']['deployment_id']
    parents=db.execute("SELECT id FROM application_upgrade_request WHERE deployment_id=? AND status='aborted' ORDER BY id",[deployment]).fetchall()
    if len(parents)>64:raise InstallConflict('保留准备收尾过多，需要有界维护。')
    if parents and 'application_upgrade_prepared_abort' not in tables:raise InstallConflict('原准备收尾审计表缺失。')
    heads={h['fingerprint'] for h in history};result=[]
    for row in parents:
        doc=read_prepared_abort(reader,db,row['id'])
        if doc['original']['head']['fingerprint'] not in heads:raise InstallConflict('准备收尾引用未知历史版本。')
        item=PreparedAbortHistory(doc);capacity_check(reader,item);result.append(item)
    return result


def capacity_check(reader,record):
    doc=record.document;parent=doc['original']['parent'];capacity=reader._capacity_document(parent)
    if reader.coordinator.capacity is None or not reader.coordinator.capacity.completed(
            parent['id'],parent['deployment_id'],epoch=capacity['operation_epoch']):
        raise InstallConflict('已结束准备的主机容量凭据不同。')


def resource_ids(record):
    ids=[row['container_id'] for row in record.document['original']['steps'].values()]
    if any(not isinstance(i,str) or len(i)!=64 for i in ids) or len(set(ids))!=len(ids):
        raise InstallConflict('原准备资源CID缺失或重复。')
    return ids


def inspect_history(reader,coordinator,catalog,context,record,transitions,vault,baseline,identities,files):
    from .retained_upgrades import _backup_resources,_state
    doc=record.document;snapshot=doc['original'];parent=snapshot['parent'];steps=snapshot['steps']
    old=ApplicationVersion(**snapshot['head']['version']);approval=parse_approval(parent['approval_doc'])
    if catalog.approve(old.release_digest,old.image_id,approval.to_release,mode=approval.mode)!=approval:
        raise InstallConflict('保留准备发行已不再是相同批准合同。')
    env=current_environments(coordinator,vault,old,baseline,transition=transitions.get(old.generation_id))
    driver_release,driver_runtime=catalog.driver(approval)
    expected={'runtime':{**env['runtime'],'CONVERSATIONS_RELEASE_DIGEST':approval.to_release},
        'migration':{**env['migration'],'CONVERSATIONS_RELEASE_DIGEST':driver_release.digest}}
    saved=vault.get('application-upgrade-env:'+parent['id'])
    if saved!=expected:raise InstallConflict('保留准备的环境不是原分离角色。')
    service=ManagedApplicationUpgrade._service(context.service,*catalog._pair(old.release_digest),
        generation=old.generation_id if old.sequence else None)
    job,data,key=_backup_resources(reader,coordinator,context.version,old,service,env,parent,steps,
        snapshot['head']['fingerprint'],identities,files)
    states={steps['backup']['container_id']:('exited',False)};names={job.name}
    if 'business_close' in steps:
        transition=ReleaseTransition(parent['id'],old.installation_id,old.business_instance_id,
            approval.from_release,approval.to_release,old.pg_epoch,old.pg_epoch+1,approval.schema_hash,
            parent['input_hash'],parent['mode'],parent['reverts'])
        driver=ManagedApplicationUpgrade._service(context.service,driver_release,driver_runtime)
        close=BusinessMaintenanceJob(driver,transition,action='close');close.environment=dict(saved['migration'])
        row=steps['business_close']
        expected={'name':close.name,'image_id':driver.image,'transition_hash':hashlib.sha256(transition.document()).hexdigest(),'action':'close'}
        if row['contract']!=expected or row['result'] is not None:raise InstallConflict('保留失败业务子任务合同不同。')
        _state(close.inspected_terminal(),row['container_id'],'exited')
        if row['container_id'] in states:raise InstallConflict('保留准备子任务重复使用CID。')
        states[row['container_id']]=('exited',False);names.add(close.name)
    if set(states)!=set(resource_ids(record)):raise InstallConflict('保留准备资源遗漏。')
    return states,names,{str(data),str(key)}
