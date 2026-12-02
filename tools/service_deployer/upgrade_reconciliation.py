"""Readonly inspection of retained original upgrade resources under new authority.

An original-step facade carries the new recovery's lease, not the dead worker's
token. It exposes no mutation methods. Proven normal phases reuse the exact
backup/native/container/storage checks. A missing stop receipt may be proven
by a fresh exact-process observation without changing the original journal;
other missing receipts/CIDs require their own explicit recovery contracts.
An optional fixed readonly native probe has its own journal and capacity owner;
it cannot stop/start application resources, publish or compensate an upgrade.
"""
from types import MappingProxyType

from .application_upgrades import authenticated_upgrade_step
from .current_deployment import retained_deployment_components as retained_restored_components
from .local_application import LocalApplication
from .managed_application_upgrade import ManagedApplicationUpgrade
from .restore_resume import RestoreResumeRequests
from .secrets_store import DeploymentSecrets
from .upgrade_backup import UpgradeBackupProducer
from .upgrade_job import UpgradeJob
from .upgrade_recovery import UpgradeRecoveryExecution,UpgradeRecoveryDecision,STEPS


class OriginalUpgradeEvidence:
    def __init__(self,execution):
        if not isinstance(execution,UpgradeRecoveryExecution):raise ValueError('原步骤观察需要独立恢复授权。')
        self.recovery=execution
        self._row=MappingProxyType(execution.check())
        self.queue=execution.requests.queue;self.permit=execution.permit
        self._native_binding=None
        self._stop_context=None
        self._discovered_application=None
        self._business_binding=None

    @property
    def row(self):return self._row

    @property
    def original(self):return self.recovery.original

    @property
    def approval(self):return self.recovery.approval

    @property
    def transition(self):return self.recovery.transition

    def check(self):
        row=self.recovery.check()
        if row!=dict(self._row):raise ValueError('原升级在资源核对期间变化。')
        return row

    def _step(self,db,name):
        parent=self.recovery._current(db)
        row=authenticated_upgrade_step(self.queue,db,parent,name)
        if name=='new_application' and self._discovered_application is not None:
            identity,contract=self._discovered_application
            if (row is None or row['container_id'] is not None or row['observation_hash'] is not None
                    or row['result'] is not None or row['contract']!=contract):
                raise ValueError('发现期间原应用空观察或意图已变化。')
            row={**row,'container_id':identity}
        if name in ('business_close','business_pause') and row is not None and row['result'] is None and self._business_binding is not None:
            from .upgrade_business_inspection import recorded_business_observation
            observed=recorded_business_observation(self.queue,db,parent,name)
            if observed is not None:
                row={**row,'recovered_result':observed.maintenance,'business_inspection_id':observed.inspection_id}
        return row

    def attach_business(self,engine,context,registry,proof):
        from .upgrade_business_inspection import UpgradeBusinessInspection,BusinessInspectionEvidence
        if type(engine) is not UpgradeBusinessInspection or not isinstance(proof,BusinessInspectionEvidence):
            raise ValueError('业务观察需要专门的固定只读证明。')
        if engine.read(self.recovery,context,registry,proof.inspection_id)!=proof:
            raise ValueError('业务观察未绑定该原任务及新恢复身份。')
        self.recovery.bind_business_inspection(engine,context,registry)
        self._business_binding=(engine,context,registry,proof.inspection_id)

    def attach_native(self,engine,context,registry,proof):
        from .upgrade_native_inspection import UpgradeNativeInspection
        if type(engine) is not UpgradeNativeInspection:raise ValueError('原生观察需要固定认证执行器。')
        if engine.read(self.recovery,context,registry,proof.inspection_id)!=proof:
            raise ValueError('新原生回执不属于这个原任务。')
        self.recovery.bind_native_inspection(engine,context,registry)
        self._native_binding=(engine,context,registry,proof.inspection_id)

    def native_proof(self):
        if self._native_binding is None:raise ValueError('原native回执缺少独立核对凭据。')
        engine,context,registry,identity=self._native_binding
        return engine.read(self.recovery,context,registry,identity)

    def inspection_resources(self):return self.recovery.inspection_resources()

    def attach_stop(self,context):
        """Bind a fresh physical observation; never backfill the old receipt."""
        if context.version!=self.original:
            raise ValueError('停止观察不是同一原版本。')
        self._stop_context=context
        self.stop_proof()

    def stop_proof(self):
        self.check()
        context=self._stop_context
        if context is None:raise ValueError('原停止结果缺少实际现场核对。')
        step=self.recovery.step('old_application')
        old=self.original
        if (step is None or step['result'] is not None or step['container_id'] is not None
                or step['contract']!={'container_id':old.container_id,'image_id':old.image_id}
                or context.service.image!=old.image_id or context.service.instance_id!=old.business_instance_id
                or context.service.deployment_id!=old.deployment_id or context.service.release.digest!=old.release_digest):
            raise ValueError('停止意图或原部署身份不符。')
        value=LocalApplication(context.service).observe_stop(context.environments['runtime'],old.container_id)
        if value!={'container_id':old.container_id,'stopped':True}:
            raise ValueError('原应用停止事实未获证明。')
        self.check()
        return value


class RestoredUpgradeRecoveryInspector:
    def __init__(self,queue,resumes,producer,*,native_inspection=None,business_inspection=None):
        from .upgrade_native_inspection import UpgradeNativeInspection
        if (not isinstance(resumes,RestoreResumeRequests) or not isinstance(producer,UpgradeBackupProducer)
                or resumes.restores.coordinator is not queue.coordinator
                or producer.capacity.coordinator is not queue.coordinator or producer.storage is None):
            raise ValueError('原升级实际核对需要同一原部署、私有存储与备份准备器。')
        self.queue,self.resumes,self.producer=queue,resumes,producer
        if native_inspection is not None and (type(native_inspection) is not UpgradeNativeInspection
                or native_inspection.queue is not queue):raise ValueError('原生核对不是同一私有升级队列。')
        self.native_inspection=native_inspection
        from .upgrade_business_inspection import UpgradeBusinessInspection
        if business_inspection is not None and (type(business_inspection) is not UpgradeBusinessInspection
                or business_inspection.queue is not queue):raise ValueError('业务查询不是同一原队列的固定检查器。')
        self.business_inspection=business_inspection

    @staticmethod
    def _unknown(reason):return UpgradeRecoveryDecision('resource_observation_required',False,reason)

    def __call__(self,execution):
        if not isinstance(execution,UpgradeRecoveryExecution) or execution.requests.queue is not self.queue:
            raise ValueError('独立恢复授权不属于此原升级队列。')
        evidence=OriginalUpgradeEvidence(execution);old=evidence.original
        steps={name:execution.step(name) for name in STEPS}
        backup=steps['backup']
        if backup is None or backup['container_id'] is None:return self._unknown('original_resources_unknown')
        if backup['result'] is None:return self._unknown('original_receipt_required')
        saved=DeploymentSecrets(self.queue.store,self.queue.coordinator.key).get('application-upgrade-env:'+evidence.row['id'])
        if saved is None:return self._unknown('original_resources_unknown')
        stopped=steps['old_application'];database=steps['database'];new=steps['new_application']
        lost_stop=stopped is not None and stopped['result'] is None
        if lost_stop and (database is not None or new is not None):
            return self._unknown('original_receipt_required')
        if database is not None and database['container_id'] is None:
            return self._unknown('original_resources_unknown')
        candidate=None
        if new is not None and new['container_id'] is None:
            from .compensation_application_discovery import find_application
            candidate=find_application(new['contract']['name'])
            if candidate is None:return self._unknown('original_resources_unknown')
        extra={}
        if old.restore_id is None:
            # The physical context has not been bound yet. Obtain only
            # authenticated candidate IDs here, then verify every full child
            # contract below; a missing context binding is not an empty list.
            auxiliary=self.native_inspection.resource_ids(execution) if self.native_inspection is not None else ()
            if self.business_inspection is not None:
                auxiliary+=self.business_inspection.resource_ids(execution)
            extra={'extra_container_ids':tuple(sorted({row['container_id'] for row in steps.values()
                if row is not None and row['container_id'] is not None}|set(auxiliary)|({candidate} if candidate else set())))}
        context=retained_restored_components(self.resumes,self.queue.catalog,old,permit=evidence.permit,**extra)
        registry=self.producer.storage.inspect_retained(execution,context)
        missing_business=any(steps[name] is not None and steps[name]['result'] is None for name in ('business_close','business_pause'))
        if missing_business:
            if self.business_inspection is None:return self._unknown('original_receipt_required')
            proof=self.business_inspection.run(execution,context,registry)
            if proof.maintenance['state']!='closed':return self._unknown('original_receipt_required')
            evidence.attach_business(self.business_inspection,context,registry,proof)
        if lost_stop:evidence.attach_stop(context)
        phase='before_stop' if stopped is None else 'quiescent'
        if database is not None:
            release,runtime=self.queue.catalog.driver(evidence.approval)
            driver=ManagedApplicationUpgrade._service(context.service,release,runtime)
            job=UpgradeJob(driver,evidence.transition);job.environment=dict(saved['migration'])
            try:actual=job.inspected(allow_created=True)
            except ValueError:
                # A killed/failed child can follow a native commit. Observe
                # its exact closed contract, without treating it as success.
                # A recorded success paired with a now-failed child is an
                # inconsistent scene; never downgrade that to a receipt probe.
                if database['result'] is not None:raise
                actual=job.inspected_terminal()
            if actual['Id']!=database['container_id']:raise ValueError('原native任务CID已变化。')
            if database['result'] is None:
                if actual['State']['Status']=='created':phase='before_native'
                elif self.native_inspection is None:return self._unknown('original_receipt_required')
                else:
                    proof=self.native_inspection.run(execution,context,registry)
                    evidence.attach_native(self.native_inspection,context,registry,proof)
                    phase='after_native' if proof.outcome=='committed' else 'before_native'
            else:phase='after_native'
        if new is not None:
            if database is None or (database['result'] is None and (evidence._native_binding is None
                    or evidence.native_proof().outcome!='committed')):
                return self._unknown('original_receipt_required')
            release,runtime=self.queue.catalog.target(evidence.approval)
            target=ManagedApplicationUpgrade._service(context.service,release,runtime,generation=evidence.row['id'])
            expected={'name':target.name,'image_id':target.image,'release_digest':release.digest,
                'generation_id':evidence.row['id'],'environment_hash':self.queue._mac(
                    b'application-upgrade-environment-v1\0',{'environment':saved['runtime']})}
            if new['contract']!=expected:raise ValueError('原应用意图不属于批准目标代次和环境。')
            actual=LocalApplication(target).inspect(saved['runtime'],allow_created=True)
            identity=candidate or new['container_id']
            if actual is None or actual['Id']!=identity:raise ValueError('原新应用CID已变化。')
            status=actual['State']['Status']
            if status not in ('created','running'):return self._unknown('original_resources_unknown')
            if candidate is not None:
                if new['observation_hash'] is not None or new['result'] is not None:
                    raise ValueError('原空应用观察含矛盾结果。')
                evidence._discovered_application=(candidate,dict(new['contract']))
                execution._discovered_application=candidate
                new={**new,'container_id':candidate}
            phase='before_start' if status=='created' else 'after_start'
        from .upgrade_resources import UpgradePhaseResources,PHASES
        after=PHASES.index(phase)>=4
        values={'release_digest':evidence.approval.to_release if after else old.release_digest,
            'pg_epoch':evidence.transition.to_epoch if after else old.pg_epoch}
        if phase=='before_stop':values['application_id']=old.container_id
        if database is not None:values['job_id']=database['container_id']
        if new is not None:values['application_id']=new['container_id']
        observer=UpgradePhaseResources(evidence,self.resumes,context,self.producer,registry)
        observed=observer.verify(phase,**values)
        execution.check()
        return UpgradeRecoveryDecision(phase,True,'original_phase_verified',observed)
