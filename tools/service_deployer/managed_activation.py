"""Trusted activation worker for an exact completed restored slot.

Only local writes are unfrozen. The application, channel workers and external
routes are never started or switched here. Retain the original exited child.
"""
import hashlib
import hmac
import json
import re

from .activation_capacity import reserve_activation,complete_verified_activation
from .backup_requests import _encoded
from .release import RESTORE_LOCAL_ACTIVATION_CAPABILITY
from .restore_activation_job import RestoreActivationJob
from .restore_completion import read_service_receipt, verify_restored_data
from .restore_continuation import review_restored_slot,review_activated_slot
from .restore_requests import RestoreRequests
from .state import InstallConflict


class ManagedActivationAdapter:
    def __init__(self, restore):
        self.restore=restore

    def supported(self, origin):
        source,target=json.loads(origin['source_doc']),json.loads(origin['target_doc'])
        release=self.restore.coordinator.releases.get(source['release_digest'])
        return bool(origin['adapter_hash']==self.restore.binding_digest and release is not None
            and RESTORE_LOCAL_ACTIVATION_CAPABILITY in release.capabilities and self.restore.supported(source,target))

    def activate(self,row,*,permit,execution):
        adapter=self.restore;adapter._require_root();permit.check(adapter.store);execution.check()
        origin=execution.queue._origin(row)
        source=json.loads(origin['source_doc'])
        recovery_key=adapter.sources.recovery_key(source)
        before=review_restored_slot(adapter,row['restore_id'],permit=permit,running=False)
        if (before.receipt['id']!=row['service_operation_id'] or before.receipt['epoch']!=row['native_epoch']
                or before.container_present or before.slot is None):
            raise InstallConflict('原恢复子任务或包内维护事实尚未核对完毕，未启用。')
        execution.claim()
        after=review_restored_slot(adapter,row['restore_id'],permit=permit,running=True)
        if any(getattr(before,key)!=getattr(after,key) for key in (
                'identity','resource_epoch','run_epoch','binding','receipt','environment','container_present')) or after.slot is None:
            raise InstallConflict('本地启用前原恢复目标发生变化。')
        original=execution.queue._origin(row);target=json.loads(original['target_doc'])
        hold=reserve_activation(adapter.coordinator,row,target,execution)
        job=RestoreActivationJob(after.job.service,row['restore_id'],execution.contract_hash,
            data=after.job.data,operation_id=row['service_operation_id'],expected_epoch=row['native_epoch'])
        job.environment=after.slot.environment
        if job._inspect(job.name) is not None:
            raise InstallConflict('原启用子任务已经存在，保留原CID，不重新创建。')
        execution.intent(name=job.name,image=job.service.image,contract_hash=execution.contract_hash)
        def created(identity):
            execution.observe(identity);hold.check();after.slot.check()
            receipt=read_service_receipt(after.job.data,row['restore_id'],after.slot.binding,
                recovery_key,adapter.max_bytes)
            if receipt!=after.receipt:raise InstallConflict('原维护代次在启用前发生变化。')
        receipt=job.run(after.slot.environment,on_created=created)
        execution.check();hold.check();after.slot.check()
        actual=job.inspected()
        with adapter.store._write() as db:
            saved=db.execute('SELECT container_id FROM restore_activation_request WHERE id=?',[row['id']]).fetchone()
        if saved is None or actual['Id']!=saved['container_id']:
            raise InstallConflict('完成子任务不是已持久的原启用CID。')
        native=read_service_receipt(after.job.data,row['restore_id'],after.slot.binding,
            recovery_key,adapter.max_bytes,activation_epoch=row['native_epoch'])
        if native!=receipt:raise InstallConflict('原子任务输出与实际维护完成记录不一致。')
        verify_restored_data(after.slot.pg,after.slot.pg_id,after.slot.values,after.slot.binding,receipt,
            after.slot.media_root,after.slot.manifest,adapter.max_bytes,local_enabled=True)
        execution.check();hold.complete()
        return receipt

    def reconcile(self,row,*,permit,check_current):
        """Authenticate the same completed native job without create/start."""
        adapter=self.restore;adapter._require_root();permit.check(adapter.store);check_current()
        origin=RestoreRequests(adapter.coordinator,adapter.sources,adapter.targets,adapter)._record(row['restore_id'])
        if not self.supported(origin):
            raise InstallConflict('原启用执行策略或发行能力已变化。')
        document=row.get('job_doc')
        if not isinstance(document,str) or not hmac.compare_digest(row.get('job_hash') or '',hmac.digest(
                adapter.coordinator.key,b'restore-local-activation-v1\0'+_encoded({'input_hash':row['input_hash'],'job_doc':document}),'sha256').hex()):
            raise InstallConflict('原启用子任务缺少认证意图，不会创建替代任务。')
        saved=json.loads(document);target=json.loads(origin['target_doc'])
        contract=hmac.digest(adapter.coordinator.key,b'restore-local-activation-v1\0'+_encoded({
            'input_hash':row['input_hash'],'purpose':'activate_local'}),'sha256').hex()
        name='siteos-cv-job-'+hashlib.sha256((row['restore_id']+':activate_local').encode()).hexdigest()[:24]
        if (set(saved)!={'name','image','contract_hash','execution_epoch'} or saved['name']!=name
                or saved['image']!=adapter.profiles[target['database_connection']]['service_image'] or saved['contract_hash']!=contract
                or type(saved['execution_epoch']) is not int or not 1<=saved['execution_epoch']<=row['epoch']
                or not isinstance(row.get('container_id'),str) or not re.fullmatch('[a-f0-9]{64}',row['container_id'])):
            raise InstallConflict('原启用子任务、执行代次或实际ID无法认证。')
        proof=review_activated_slot(adapter,row['restore_id'],permit=permit,activation_epoch=row['native_epoch'])
        if (proof.slot is None or proof.receipt['id']!=row['service_operation_id']
                or proof.receipt['epoch']!=row['native_epoch']+1 or proof.receipt['state']!='succeeded'):
            raise InstallConflict('原目标未证明已完成本地启用。')
        job=RestoreActivationJob(proof.job.service,row['restore_id'],contract,data=proof.job.data,
            operation_id=row['service_operation_id'],expected_epoch=row['native_epoch'])
        job.environment=proof.slot.environment
        actual=job._inspect(job.name)
        if actual is not None:
            actual=job.inspected()
            if (actual['Id']!=row['container_id'] or any(
                    not isinstance(actual['State'].get(key),str) or not actual['State'][key]
                    or len(actual['State'][key])>128 or actual['State'][key]=='0001-01-01T00:00:00Z'
                    for key in ('StartedAt','FinishedAt'))):
                raise InstallConflict('原启用子任务ID或完成时间无法核对。')
        elif job._inspect(row['container_id']) is not None:
            raise InstallConflict('原启用CID仍存在但名称或归属发生变化。')
        check_current();proof.slot.check()
        complete_verified_activation(adapter.coordinator,row,target,saved['execution_epoch'],check_current=check_current)
        check_current()
        return proof.receipt
