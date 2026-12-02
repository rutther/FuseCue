"""Authenticate an original completed activation and its retained fixed job.

Historical proof does not require the old maintenance phase and never changes
it. It is not current native PG/upgrade admission. The service supplied to the
inspector must be reconstructed from approved historical runtime metadata and
authenticated current deployment resources, never Web fields.
"""
from dataclasses import dataclass,field
import hashlib
import hmac
import json
from pathlib import Path
import re

from .backup_requests import _encoded,_identity
from .coordinator import OperationPermit
from .restore_activation import RestoreActivationRequests
from .state import InstallConflict


@dataclass(frozen=True)
class CompletedActivation:
    activation_id:str
    restore_id:str
    installation_id:str
    container_id:str
    image_id:str
    name:str
    contract_hash:str
    native_operation_id:str
    native_epoch:int
    execution_epoch:int
    native_receipt:dict=field(repr=False)
    source:dict=field(repr=False)
    target:dict=field(repr=False)
    execution_ready:bool=field(default=False,init=False)


def completed_activation(queue,identity,*,permit):
    if (not isinstance(queue,RestoreActivationRequests) or not isinstance(permit,OperationPermit)
            or permit.coordinator is not queue.restores.coordinator):
        raise ValueError('历史启用核对需要原队列和部署互斥授权。')
    permit.check(queue.store);identity=_identity(identity)
    with queue.store._write() as db:
        row=queue._authenticated(db.execute('SELECT * FROM restore_activation_request WHERE id=?',[identity]).fetchone())
        origin=queue.restores._authenticated(db.execute('SELECT * FROM restore_request WHERE id=?',[row['restore_id']]).fetchone())
        if (origin['result_doc'] is None or not hmac.compare_digest(origin['result_hash'] or '',
                queue.restores._hash({'input_hash':origin['input_hash'],'result_doc':origin['result_doc']}))):
            raise InstallConflict('原恢复完成凭据无法认证。')
        restored=queue.restores._checked_result(origin,json.loads(origin['result_doc']))
        if (row['status']!='succeeded' or row['installation_id']!=origin['installation_id']
                or row['restore_hash']!=origin['input_hash'] or row['restore_result_hash']!=origin['result_hash']
                or row['service_operation_id']!=restored['operation']['id']
                or row['native_epoch']!=restored['operation']['epoch']
                or type(row['native_epoch']) is not int or row['result_doc'] is None
                or not hmac.compare_digest(row['result_hash'] or '',queue._hash({
                    'input_hash':row['input_hash'],'result_doc':row['result_doc']}))):
            raise InstallConflict('原启用完成结果与原恢复/执行身份不符。')
        receipt=queue._checked_result(row,json.loads(row['result_doc']))
        document=row.get('job_doc')
        if not isinstance(document,str) or not hmac.compare_digest(row.get('job_hash') or '',
                queue._hash({'input_hash':row['input_hash'],'job_doc':document})):
            raise InstallConflict('原启用任务缺少认证意图。')
        saved=json.loads(document);source=json.loads(origin['source_doc']);target=json.loads(origin['target_doc'])
        name='siteos-cv-job-'+hashlib.sha256((row['restore_id']+':activate_local').encode()).hexdigest()[:24]
        contract=queue._hash({'input_hash':row['input_hash'],'purpose':'activate_local'})
        image=queue.restores.adapter.profiles[target['database_connection']]['service_image']
        if (set(saved)!={'name','image','contract_hash','execution_epoch'} or saved['name']!=name
                or saved['image']!=image or saved['contract_hash']!=contract
                or type(saved['execution_epoch']) is not int or not 1<=saved['execution_epoch']<=row['epoch']
                or not isinstance(row.get('container_id'),str) or not re.fullmatch('[a-f0-9]{64}',row['container_id'])):
            raise InstallConflict('原启用任务的镜像、合同、代次或容器身份不符。')
    permit.check(queue.store)
    return CompletedActivation(identity,row['restore_id'],row['installation_id'],row['container_id'],image,name,
        contract,row['service_operation_id'],row['native_epoch'],saved['execution_epoch'],receipt,source,target)


def inspect_retained_activation(queue,identity,service,recovery_root,*,permit):
    from .docker_service import DockerService
    from .restore_activation_job import RestoreActivationJob
    from .restore_completion import read_service_receipt
    from .secrets_store import DeploymentSecrets
    from .restore_contract import RestoreBinding
    from .restore_resources import RestoreResources
    from .execution_resources import directory_identity
    proof=completed_activation(queue,identity,permit=permit)
    if (not isinstance(service,DockerService) or service.image!=proof.image_id
            or service.release.digest!=proof.source['release_digest']
            or service.deployment_id!=proof.target['deployment_id']
            or service.instance_id!=proof.source['business_instance_id']
            or Path(recovery_root)!=Path(proof.target['roots']['temporary']['path'])/'recovery'):
        raise InstallConflict('保留启用任务需要原发行及原物理目标，不使用当前新发行替换历史。')
    adapter=queue.restores.adapter
    reattachment=(queue.restores.coordinator,proof.restore_id,hashlib.sha256(_encoded(proof.target)).hexdigest())
    adapter.targets.verify_owned(proof.target,reattachment=reattachment)
    with queue.store._write() as db:
        run=db.execute('SELECT resource_epoch FROM restore_run WHERE request_id=?',[proof.restore_id]).fetchone()
        origin=queue.restores._authenticated(db.execute('SELECT * FROM restore_request WHERE id=?',[proof.restore_id]).fetchone())
    if run is None:raise InstallConflict('原恢复资源代次缺失。')
    records=RestoreResources.read_existing(queue.restores,proof.restore_id,run['resource_epoch'])
    from .storage_reattachment_state import historical_identity_matches
    if (not historical_identity_matches(queue.restores.coordinator,owner_kind='restore',owner_id=proof.restore_id,
                contract_hash=hashlib.sha256(_encoded(records['recovery']['contract'])).hexdigest(),
                role='recovery',target='temporary',path=str(recovery_root),deployment_id=proof.target['deployment_id'],
                historical=records['recovery']['observed'],actual=directory_identity(Path(recovery_root)))
            or records[service.network]['observed']['id']!=service.network_id):
        raise InstallConflict('原启用目录或专用网络已变化。')
    saved=DeploymentSecrets(queue.store,queue.restores.coordinator.key).get('restore-env:'+proof.restore_id)
    if (not isinstance(saved,dict) or set(saved)!={'runtime','migration'}
            or not all(isinstance(v,dict) for v in saved.values())
            or saved['runtime'].get('CONVERSATIONS_DB_USER')==saved['migration'].get('CONVERSATIONS_DB_USER')
            or saved['runtime'].get('CONVERSATIONS_RELEASE_DIGEST')!=service.release.digest
            or saved['runtime'].get('CONVERSATIONS_INSTANCE_ID')!=service.instance_id
            or saved['migration'].get('CONVERSATIONS_RELEASE_DIGEST')!=service.release.digest
            or saved['migration'].get('CONVERSATIONS_INSTANCE_ID')!=service.instance_id):
        raise InstallConflict('原启用私有环境缺失或角色/发行不符，不生成替代凭据。')
    job=RestoreActivationJob(service,proof.restore_id,proof.contract_hash,data=recovery_root,
        operation_id=proof.native_operation_id,expected_epoch=proof.native_epoch)
    # Activation changes the native maintenance state through the runtime role;
    # only restore/provision/schema jobs use the separate migrator credentials.
    job.environment=saved['runtime'];service.release.revalidate();service._validate_image();service._validate_network()
    actual=job.inspected()
    if (actual['Id']!=proof.container_id or any(not isinstance(actual['State'].get(k),str)
            or not actual['State'][k] or actual['State'][k]=='0001-01-01T00:00:00Z'
            for k in ('StartedAt','FinishedAt'))):
        raise InstallConflict('原退出启用容器的精确ID或完成时间不符。')
    binding=RestoreBinding(**json.loads(origin['result_doc'])['binding'])
    native=read_service_receipt(recovery_root,proof.restore_id,binding,
        adapter.sources.backups.adapter.key,adapter.max_bytes,activation_epoch=proof.native_epoch)
    if native!=proof.native_receipt:raise InstallConflict('原包内回执与认证启用结果不符。')
    if completed_activation(queue,identity,permit=permit)!=proof:
        raise InstallConflict('核对期间原启用记录发生变化。')
    adapter.targets.verify_owned(proof.target,reattachment=reattachment);permit.check(queue.store)
    return proof
