"""Exact readonly observations for normal phases and authorized original review.

It consumes an active original execution or the distinct readonly original-step
facade backed by a new recovery's authority, plus retained deployment identities
and authenticated step records. It never revives the interrupted worker.
Unknown resources or results are retained; this module never creates, starts,
stops, removes, restores, publishes or adopts a resource.
"""
from dataclasses import dataclass
import hashlib
import hmac
import stat

from .application_upgrades import UpgradeExecution
from .application_version_origin import restored_application_provenance
from .backup_archive import HEADER_LIMIT,_digest
from .backup_job import BackupJob
from .control_files import file_bytes
from .current_restored_application import RetainedDeploymentComponents
from .current_deployment import current_deployment_components as current_restored_components,installed_provenance
from .deployment_inventory import DeploymentContainerInventory
from .execution_resources import directory_identity
from .local_application import LocalApplication
from .managed_application_upgrade import ManagedApplicationUpgrade,UpgradeDeployment
from .restore_completion import _application_snapshot,verify_transition_application_state,verify_pending_transition_application_state
from .restore_continuation import pg_owned_and_quiescent
from .restore_resume import RestoreResumeRequests
from .restored_upgrade_inspector import RestoredDeploymentInspector
from .retained_activation import CompletedActivation
from .secrets_store import DeploymentSecrets
from .storage import StorageRegistry
from .upgrade_backup import UpgradeBackupProducer,read_backup_receipt
from .upgrade_job import UpgradeJob
from .business_maintenance_job import BusinessMaintenanceJob
from .business_maintenance import parse_business_state
from .release import CHANNEL_SWITCH_MAINTENANCE_CAPABILITY


PHASES=('preflight','before_stop','quiescent','before_native','after_native','before_start','after_start')


def _recovery_execution(value):
    from .upgrade_reconciliation import OriginalUpgradeEvidence
    from .upgrade_continuation import ContinuedUpgradeExecution
    from .upgrade_compensation_scene import OriginalCompensationEvidence
    return isinstance(value,(OriginalUpgradeEvidence,ContinuedUpgradeExecution,OriginalCompensationEvidence))


@dataclass(frozen=True)
class UpgradePhaseObservation:
    phase:str
    head_fingerprint:str
    old_application_id:str
    database_id:str
    native_epoch:int
    resources:int
    inspection_ids:tuple=()
    retained_ids:tuple=()
    attempt_ids:tuple=()
    application_id:str=None


class UpgradePhaseResources:
    def __init__(self,execution,resumes,context,producer,registry):
        from .upgrade_reconciliation import OriginalUpgradeEvidence
        from .upgrade_compensation_scene import OriginalCompensationEvidence
        from .prepared_upgrade_abort import PreparedAbortEvidence
        if (not isinstance(execution,(UpgradeExecution,OriginalUpgradeEvidence,OriginalCompensationEvidence,PreparedAbortEvidence)) or not isinstance(resumes,RestoreResumeRequests)
                or not isinstance(context,RetainedDeploymentComponents)
                or not isinstance(producer,UpgradeBackupProducer) or not isinstance(registry,StorageRegistry)
                or resumes.restores.coordinator is not execution.queue.coordinator
                or producer.capacity.coordinator is not execution.queue.coordinator
                or registry.target_instance!=context.version.deployment_id):
            raise ValueError('阶段核对需要同一原执行器、可信部署身份、备份策略与容量根。')
        execution.check()
        if context.version!=execution.original:
            raise ValueError('此阶段核对需要同一恢复来源的当前原版本。')
        self.execution,self.context,self.producer,self.registry=execution,context,producer,registry
        self.resumes=resumes;self.original=context.version
        self.retained=RestoredDeploymentInspector(resumes,execution.queue.catalog)
        self.identities={key:directory_identity(path) for key,path in context.paths.items()}
        self.history=None
        from .retained_prepared_aborts import has_prepared_aborts
        if context.version.sequence or has_prepared_aborts(execution.queue.store,context.version.deployment_id):
            from .retained_upgrades import inspect_retained_upgrades
            self.history=inspect_retained_upgrades(execution.queue.coordinator,execution.queue.catalog,
                context,permit=execution.permit)

    def _steps(self,phase):
        e=self.execution
        count=PHASES.index(phase)
        expected=set() if count==0 else {'backup'}
        if count>=2:expected.add('old_application')
        if count>=3:expected.add('database')
        if count>=5:expected.add('new_application')
        with e.queue.store._write() as db:
            actual={row[0] for row in db.execute('SELECT step FROM application_upgrade_step WHERE request_id=?',[e.row['id']])}
            business=CHANNEL_SWITCH_MAINTENANCE_CAPABILITY in e.queue.catalog.driver(e.approval)[0].capabilities
            if business:
                # Before stop/after stop, the fixed child may be durably created
                # but not yet started. It must be inspected, never ignored.
                if count>=1 and ('business_close' in actual or count>=2):expected.add('business_close')
                if count>=2 and ('business_pause' in actual or count>=3):expected.add('business_pause')
            if actual!=expected:raise ValueError('原资源步骤与明确阶段不一致，未忽略或重放未知步骤。')
            steps={key:e._step(db,key) for key in expected}
        for key,row in steps.items():
            if key!='old_application' and row['container_id'] is None:
                raise ValueError('原创建结果尚无登记CID，必须走原资源发现核对。')
            needs_result=key in ('backup','old_application') or key=='database' and count>=4
            needs_result=needs_result or key=='business_close' and count>=2 or key=='business_pause' and count>=3
            from .upgrade_reconciliation import OriginalUpgradeEvidence
            if (key=='old_application' and row['result'] is None
                    and isinstance(e,OriginalUpgradeEvidence) and e._stop_context is not None):
                row['recovered_result']=e.stop_proof()
            if key=='database' and row['result'] is None and _recovery_execution(e) and e._native_binding is not None:
                proof=e.native_proof()
                expected_outcome='committed' if count>=4 else 'not_committed'
                if (proof.original_container_id!=row['container_id'] or proof.upgrade_id!=e.row['id']
                        or proof.outcome!=expected_outcome):
                    raise ValueError('新核对凭据没有绑定该原native子任务及准确前后阶段。')
                row['recovered_outcome']=proof.outcome
                row['recovered_result']=proof.transition_receipt
                row['recovery_inspection_id']=proof.inspection_id
            if needs_result and row['result'] is None:
                if key not in ('database','old_application','business_close','business_pause') or row.get('recovered_result') is None:
                    raise ValueError('原阶段缺少完成凭据。')
        return steps

    def _environments(self,phase):
        e=self.execution;old=self.context.environments
        saved=DeploymentSecrets(e.queue.store,e.queue.coordinator.key).get('application-upgrade-env:'+e.row['id'])
        if phase=='preflight':
            if saved is not None:raise ValueError('只读预检前已有本次私有环境，需要核对原准备。')
            return None
        driver=e.queue.catalog.driver(e.approval)[0]
        expected={'runtime':{**old['runtime'],'CONVERSATIONS_RELEASE_DIGEST':e.approval.to_release},
            'migration':{**old['migration'],'CONVERSATIONS_RELEASE_DIGEST':driver.digest}}
        if saved!=expected:raise ValueError('原升级私有环境与固定驱动或分离角色不同。')
        return saved

    def _backup(self,step):
        e=self.execution;c=self.context;proof=step['result'];maximum=step['contract']['max_bytes']
        suffix=hashlib.sha256(c.version.deployment_id.encode()).hexdigest()[:24]
        data=self.registry.roots['backup']/('siteos-cv-upgrade-backup-'+suffix)/'data'
        key=e.queue.store.root/('upgrade-backup-'+e.row['id'])/'recovery.key'
        job=BackupJob(c.service,data,key,e.row['id'],step['contract_hash'],maximum)
        job.environment=dict(c.environments['migration'])
        inspected=job.inspected()
        if (job.name!=step['contract']['name'] or inspected['Id']!=step['container_id']
                or inspected['State']['Status']!='exited' or inspected['State']['Running'] is not False
                or not hmac.compare_digest(key.read_bytes(),self.producer.key)
                or not hmac.compare_digest(file_bytes(self.producer.key_file,private=True,limit=32),self.producer.key)):
            raise ValueError('原备份CID、完成状态或恢复密钥已变化。')
        receipt=read_backup_receipt(data,e.row['id'],c.version,self.producer.key,maximum)
        if receipt['id']!=proof['service_operation_id']:raise ValueError('原备份native结果与Root凭据不同。')
        archive=data/receipt['id']/'backup.scb'
        info=archive.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:
            raise ValueError('原备份归档不再是独占普通文件。')
        with archive.open('rb') as stream:size,digest=_digest(stream,maximum+HEADER_LIMIT+64)
        if (size,digest)!=(proof['archive_bytes'],proof['archive_sha256']):
            raise ValueError('原已验证备份归档在准备后发生变化。')
        return job

    @staticmethod
    def _state(row,identifier,status):
        running=status=='running'
        if (row is None or row.get('Id')!=identifier or row['State']['Status']!=status
                or row['State']['Running'] is not running):
            raise ValueError('原容器的精确CID或阶段状态已变化。')

    def _native(self,phase,*,transition=None,side=None,quiescent=None,observed_fingerprint=None):
        e=self.execution;c=self.context
        pg_owned_and_quiescent(c.database,c.database_id,c.values,e.original.restore_id or e.original.installation_id,allow_application=True)
        fingerprint=_application_snapshot(c.database,c.database_id,c.values,native=True).get('initialization_fingerprint')
        origin=(restored_application_provenance(self.resumes,e.original,fingerprint,permit=e.permit)
            if e.original.restore_id is not None else installed_provenance(self.resumes,c,fingerprint,permit=e.permit))
        if origin!=c.origin:
            raise ValueError('维护阶段原初始化身份已变化。')
        if observed_fingerprint is not None and observed_fingerprint!=fingerprint:
            raise ValueError('反向查询观察与当前原初始化身份不同。')
        from .upgrade_reconciliation import OriginalUpgradeEvidence
        if _recovery_execution(e) and e._native_binding is not None:
            observed=e.native_proof().initialization_fingerprint
            if observed is not None and observed!=fingerprint:
                raise ValueError('原生状态观察与当前原实例的初始化身份不同。')
        if side is None:side='after' if PHASES.index(phase)>=4 else 'before'
        if quiescent is None:quiescent=phase in ('quiescent','before_native','after_native','before_start')
        if side=='either':
            return verify_pending_transition_application_state(c.database,c.database_id,c.values,transition,c.paths['media'],fingerprint,
                **({'allow_uninitialized_media':True} if e.original.restore_id is None else {}))
        return verify_transition_application_state(c.database,c.database_id,c.values,transition or e.transition,c.paths['media'],fingerprint,
            side=side,quiescent=quiescent,
            **({'allow_uninitialized_media':True} if e.original.restore_id is None else {}))

    def verify(self,phase,**arguments):
        return self._verify(phase,arguments)

    def verify_prepared_abort(self):
        from .prepared_upgrade_abort import PreparedAbortEvidence
        if not isinstance(self.execution,PreparedAbortEvidence):raise ValueError('准备收尾只接受独立原任务授权。')
        e=self.execution
        return self._verify('before_stop',{'release_digest':e.original.release_digest,
            'pg_epoch':e.original.pg_epoch,'application_id':e.original.container_id},prepared_abort=True)

    def verify_compensation_original(self,*,target_state,reverse_phase=None,query_current=None,query_retiring=None,query_discovery=None,
            attempt_current=None,check_space=True,application_phase=None,application_candidate=None,attempt_discovery=None,reverse_candidate=None):
        from .upgrade_compensation_scene import OriginalCompensationEvidence,CompensationOriginalObservation
        e=self.execution
        if not isinstance(e,OriginalCompensationEvidence):raise ValueError('补偿场景只接受新的真实补偿授权。')
        native=e.step('database');target=e.step('new_application')
        if native is None or native['container_id'] is None:raise ValueError('原native CID未知。')
        if target is None:
            if target_state is not None:raise ValueError('原任务没有目标应用步骤。')
            phase='after_native'
        else:
            if target_state not in ('created','running','exited'):raise ValueError('原目标不处于可核对状态。')
            phase='before_start' if target_state=='created' else 'after_start'
        values={'release_digest':e.approval.to_release,'pg_epoch':e.transition.to_epoch,'job_id':native['container_id']}
        if target is not None:values['application_id']=target['container_id']
        from .upgrade_compensation_query import CompensationQueryRecords
        query_resources,query_proofs=CompensationQueryRecords(e.queue).resources(e.execution,self.context,self.producer,self.registry,
            current=query_current,retiring=query_retiring,discovery=query_discovery)
        from .upgrade_compensation_attempt import CompensationAttemptRecords
        attempt_resources,attempt_proofs=CompensationAttemptRecords(e.queue).resources(e.execution,self.context,self.producer,self.registry,
            current=attempt_current,discovery=attempt_discovery)
        reverse=None
        if reverse_phase is not None:
            from .upgrade_compensation_native import reverse_resource
            stop=e.execution.step('stop_target')
            if target_state=='running' or (target is not None and (stop is None or stop['container_id']!=target['container_id']
                    or stop['result']!={'container_id':target['container_id'],'quiescent':True,'state':target_state})):
                raise ValueError('反向原生转换前目标尚未保持已认证的静止状态。')
            reverse=reverse_resource(e.execution,self.context,self.producer,self.registry,reverse_phase,
                proofs=(*query_proofs,*attempt_proofs),check_space=check_space,candidate_id=reverse_candidate)
        compensated_application=None
        if application_phase is not None:
            from .upgrade_compensation_application import application_resource
            if reverse is None or reverse.side!='after':raise ValueError('补偿应用必须在反向提交后核对。')
            compensated_application=application_resource(e.execution,self.context,self.producer,self.registry,application_phase,
                candidate_id=application_candidate)
        observed=self._verify(phase,values,compensation=True,target_state=target_state,reverse=reverse,
            query_resources=query_resources,attempt_resources=attempt_resources,compensated_application=compensated_application)
        return CompensationOriginalObservation(e.execution.row['operation_id'],e.execution.row['id'],e.row['id'],
            observed.head_fingerprint,e.execution.row['root_epoch'],observed.native_epoch,
            target['container_id'] if target else None,target_state,observed.resources,observed.inspection_ids,observed.retained_ids,
            reverse.container_id if reverse else None,observed.attempt_ids,
            compensated_application.container_id if compensated_application else None,
            compensated_application.status if compensated_application else None,reverse.status if reverse else None)

    def _verify(self,phase,arguments,*,compensation=False,target_state=None,reverse=None,query_resources=(),attempt_resources=(),
            compensated_application=None,prepared_abort=False):
        from .prepared_upgrade_abort import PreparedAbortEvidence
        if isinstance(self.execution,PreparedAbortEvidence)!=(prepared_abort is True):
            raise ValueError('原准备收尾不能冒充普通阶段执行或反向恢复。')
        if prepared_abort and phase!='before_stop':raise ValueError('准备收尾只能观察未切换阶段。')
        if phase not in PHASES:raise ValueError('未知升级核对阶段。')
        e=self.execution;c=self.context;old=e.original;e.check();row=e.queue._record(e.row['id'])
        if (phase=='preflight')!=(row['root_epoch'] is None):raise ValueError('原claim边界与核对阶段不一致。')
        steps=self._steps(phase);saved=self._environments(phase)
        after=PHASES.index(phase)>=4
        expected={'release_digest':e.approval.to_release if after else old.release_digest,
            'pg_epoch':e.transition.to_epoch if after else old.pg_epoch}
        if phase in ('preflight','before_stop'):expected['application_id']=old.container_id
        if 'database' in steps:expected['job_id']=steps['database']['container_id']
        if 'new_application' in steps:expected['application_id']=steps['new_application']['container_id']
        if arguments!=expected:raise ValueError('阶段参数未绑定原CID、转换发行和native代次。')
        activation=self.retained._activation(c,e.permit)
        if old.restore_id is not None and not isinstance(activation,CompletedActivation):raise ValueError('原启用任务缺少认证合同。')
        if old.restore_id is None and activation is not None:raise ValueError('普通部署不能借用恢复启用任务。')
        states={old.container_id:('running',True) if phase in ('preflight','before_stop') else ('exited',False),
            c.database_id:('running',True)}
        names={c.service.name,c.database.name}
        if activation is not None:
            states[activation.container_id]=('exited',False);names.add(activation.name)
        paths=set(str(p) for p in c.paths.values())
        if self.history is not None:
            self.history.check(permit=e.permit)
            if set(states)&set(self.history.states):raise ValueError('当前资源与历史保留CID重复。')
            states.update(self.history.states);names.update(self.history.names);paths.update(self.history.paths)
        from .upgrade_reconciliation import OriginalUpgradeEvidence
        auxiliary=(*(e.inspection_resources() if _recovery_execution(e) else ()),*query_resources)
        for resource in (*auxiliary,*attempt_resources):
            states[resource.container_id]=(resource.status,False);names.add(resource.name)
        old_app=LocalApplication(c.service)
        self._state(old_app.inspect(c.environments['runtime']),old.container_id,states[old.container_id][0])
        stop=steps.get('old_application')
        if stop is not None and (stop['result'] or stop.get('recovered_result'))!={'container_id':old.container_id,'stopped':True}:
            raise ValueError('原停止完成凭据与精确应用不符。')
        if phase in ('preflight','before_stop'):
            if c.service.health(container_id=old.container_id)!={'status':'ready','instance_id':old.business_instance_id,'release_digest':old.release_digest}:
                raise ValueError('停止前原应用健康身份变化。')
        if 'backup' in steps:
            backup=self._backup(steps['backup']);states[steps['backup']['container_id']]=('exited',False)
            names.add(backup.name);paths.update((str(backup.data),str(backup.key_file)))
        if 'database' in steps:
            driver_release,driver_runtime=e.queue.catalog.driver(e.approval)
            driver=ManagedApplicationUpgrade._service(c.service,driver_release,driver_runtime)
            job=UpgradeJob(driver,e.transition);job.environment=dict(saved['migration'])
            recovered_outcome=steps['database'].get('recovered_outcome')
            status='created' if phase=='before_native' and recovered_outcome is None else 'exited'
            recovered=steps['database'].get('recovered_result')
            inspected=job.inspected_terminal() if recovered_outcome is not None else job.inspected(allow_created=status=='created')
            self._state(inspected,steps['database']['container_id'],status)
            states[steps['database']['container_id']]=(status,False);names.add(job.name)
            if after:
                # The fixed job uses log-driver=none. Its original attached
                # stdout was authenticated by native_result, or a separately
                # journaled readonly probe recovered the original native UUID.
                # Missing proof still fails in _steps; Docker logs are not a
                # recovery channel and the original Root row stays immutable.
                job.receipt({'status':'completed','action':'apply','transition':steps['database']['result'] or recovered})
        for key in ('business_close','business_pause'):
            if key not in steps:continue
            action=key.removeprefix('business_');record=steps[key]
            driver_release,driver_runtime=e.queue.catalog.driver(e.approval)
            driver=ManagedApplicationUpgrade._service(c.service,driver_release,driver_runtime)
            job=BusinessMaintenanceJob(driver,e.transition,action=action)
            job.environment=dict(saved['migration'])
            contract={'name':job.name,'image_id':driver.image,
                'transition_hash':hashlib.sha256(e.transition.document()).hexdigest(),'action':action}
            if record['contract']!=contract:raise ValueError('原业务维护子任务不是固定版本合同。')
            status='exited' if prepared_abort else 'created' if record['result'] is None else 'exited'
            recovered=record.get('recovered_result') if record.get('business_inspection_id') is not None else None
            if recovered is not None:status='exited'
            actual=job.inspected_terminal() if prepared_abort or recovered is not None else job.inspected(allow_created=status=='created')
            self._state(actual,record['container_id'],status)
            if record['result'] is not None or recovered is not None:
                proof=(parse_business_state(e.transition,recovered,action='inspect') if recovered is not None
                    else job.receipt({'maintenance':record['result']})['maintenance'])
                if recovered is not None and proof['state']!='closed':raise ValueError('业务后置状态尚未证明关闭。')
                if (proof['release_digest'],proof['epoch'])!=(e.transition.from_release,e.transition.from_epoch):
                    raise ValueError('原关闭或排空凭据未绑定原native版本。')
                closed=steps.get('business_close')
                close_result=(closed['result'] or closed.get('recovered_result')) if closed else None
                if action=='pause' and (close_result is None or any(proof[k]!=close_result[k]
                        for k in ('snapshot_hash','accounts'))):
                    raise ValueError('原排空凭据改变了已保存渠道开关。')
            states[record['container_id']]=(status,False);names.add(job.name)
        if 'new_application' in steps:
            environment_hash=e.queue._mac(b'application-upgrade-environment-v1\0',{'environment':saved['runtime']})
            if steps['new_application']['contract']['environment_hash']!=environment_hash:
                raise ValueError('原新应用环境摘要与私有runtime不同，不能启动或发布。')
            release,runtime=e.queue.catalog.target(e.approval)
            target=ManagedApplicationUpgrade._service(c.service,release,runtime,generation=e.row['id'])
            status=target_state if compensation else 'created' if phase=='before_start' else 'running'
            self._state(LocalApplication(target).inspect(saved['runtime'],allow_created=status=='created'),
                steps['new_application']['container_id'],status)
            states[steps['new_application']['container_id']]=(status,status=='running');names.add(target.name)
            if phase=='after_start' and not compensation and target.health(container_id=steps['new_application']['container_id'])!={
                    'status':'ready','instance_id':old.business_instance_id,'release_digest':e.approval.to_release}:
                raise ValueError('新应用健康身份不符，不能发布。')
        if reverse is not None:
            states[reverse.container_id]=(reverse.status,False);names.add(reverse.parts.job.name)
        has_compensated_application=compensated_application is not None and compensated_application.container_id is not None
        if compensated_application is not None:
            names.add(compensated_application.parts.service.name)
            if has_compensated_application:
                states[compensated_application.container_id]=(compensated_application.status,compensated_application.status=='running')
        if len(states)!=2+(activation is not None)+sum(key in steps for key in ('backup','business_close','business_pause','database','new_application'))+len(auxiliary)+len(attempt_resources)+(len(self.history.states) if self.history else 0)+(reverse is not None)+has_compensated_application:
            raise ValueError('原资源CID在多个用途间重复。')
        native_phase='after_native' if compensation and target_state=='exited' else phase
        def native_check():
            if reverse is None:
                result=self._native(native_phase)
                if prepared_abort:
                    # Deliberately narrow, independent readonly proof. A
                    # journal of ANY prior business maintenance needs its own
                    # typed inspection path; absence cannot mean 'closed'.
                    import json,re
                    database=c.values.get('database')
                    if not isinstance(database,str) or not re.fullmatch('conv_[a-f0-9]{24}',database):
                        raise ValueError('准备收尾数据库身份无效。')
                    response=c.database._run(['exec','--env',
                        'PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=3000 -c lock_timeout=1000',
                        c.database_id,'psql','-X','-A','-t','-q','-U','postgres','-d',database,'-v','ON_ERROR_STOP=1',
                        '-c',"SELECT json_build_object('business_journal_absent',NOT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname='siteos_business_control'))"],timeout=15)
                    if not isinstance(response.stdout,bytes) or len(response.stdout)>128:
                        raise ValueError('业务维护日志只读证明响应无效。')
                    document=json.loads(response.stdout)
                    if (not isinstance(document,dict) or set(document)!={'business_journal_absent'}
                            or document['business_journal_absent'] is not True):
                        raise ValueError('业务维护日志存在或未知，不能按原业务未关闭收尾。')
                return result
            else:return self._native(native_phase,transition=reverse.transition,side=reverse.side,
                quiescent=not (has_compensated_application and compensated_application.status=='running'),
                observed_fingerprint=reverse.proof.initialization_fingerprint if reverse.proof else None)
        first_native=native_check()
        inventory=DeploymentContainerInventory(c.service,deployment_id=old.deployment_id,
            network_name=c.service.network,network_id=old.network_id,protected_paths=tuple(sorted(paths)),
            expected_ids=frozenset(states),namespace_refs=frozenset((*states,*names)),
            loopback_port=old.loopback_port,key=e.queue.coordinator.key).observe()
        if (len(inventory.containers)!=len(states) or {r.container_id for r in inventory.containers}!=set(states)
                or any((r.status,r.running)!=states[r.container_id] for r in inventory.containers)):
            raise ValueError('完整清单有未知资源或原运行/停止状态不同，未继续执行。')
        final_native=native_check()
        if reverse is not None and reverse.side=='either' and first_native.epoch!=final_native.epoch:
            raise ValueError('原待查询native状态在完整资源核对期间发生变化。')
        if self.identities!={key:directory_identity(path) for key,path in c.paths.items()}:
            raise ValueError('阶段核对期间原目录发生变化。')
        e.check()
        if self.history is not None:self.history.check(permit=e.permit)
        if e.queue._record(e.row['id'])!=row or self._steps(phase)!=steps:
            raise ValueError('阶段核对期间原请求或资源记录发生变化。')
        return UpgradePhaseObservation(phase,e.row['expected_head'],old.container_id,c.database_id,
            (final_native.epoch if reverse.side=='either' else reverse.transition.to_epoch if reverse.side=='after' else reverse.transition.from_epoch) if reverse else
                e.transition.to_epoch if after else old.pg_epoch,len(states),tuple(sorted(r.container_id for r in auxiliary)),
            tuple(sorted(self.history.states)) if self.history else (),tuple(sorted(r.container_id for r in attempt_resources)),
            steps['new_application']['container_id'] if 'new_application' in steps else None)


def restored_upgrade_deployment(execution,resumes,producer):
    """Compose the fixed normal path from private configuration, not HTTP data.

    This factory is staged until the original-task recovery engine is present;
    assembling it alone must not advertise an executable upgrade in the agent.
    """
    if (not isinstance(execution,UpgradeExecution) or not isinstance(resumes,RestoreResumeRequests)
            or not isinstance(producer,UpgradeBackupProducer) or producer.storage is None
            or resumes.restores.coordinator is not execution.queue.coordinator
            or producer.capacity.coordinator is not execution.queue.coordinator):
        raise ValueError('升级装配缺少同一私有准备器、恢复控制器或存储策略。')
    execution.check()
    context=current_restored_components(resumes,execution.queue.catalog,execution.original,permit=execution.permit)
    registry=producer.storage.observe(context,permit=execution.permit)
    observer=UpgradePhaseResources(execution,resumes,context,producer,registry)
    return UpgradeDeployment(context.service,context.environments['runtime'],context.environments['migration'],
        observer.verify,lambda original:producer.prepare(original,context))
