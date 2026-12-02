"""Narrow deployment agent: public metadata/queue/status, private worker execution."""
from dataclasses import asdict
import os
from pathlib import Path
import stat
from .storage import StorageSnapshot, _checked_directory
from .control_protocol import PROTOCOL_VERSION
from .state import InstallConflict


class AgentBusy(RuntimeError):
    pass


class AgentLease:
    def __init__(self, root):
        self.root, self.fd = _checked_directory(Path(root)), None

    def __enter__(self):
        if os.name != 'posix':
            raise AgentBusy('部署代理锁当前要求Linux。')
        import fcntl
        try:
            self.fd = os.open(self.root / 'agent.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            row = os.fstat(self.fd)
            if not stat.S_ISREG(row.st_mode) or row.st_nlink != 1 or row.st_mode & 0o077:
                raise AgentBusy('代理锁文件不安全。')
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, AgentBusy):
            if self.fd is not None:
                os.close(self.fd)
                self.fd = None
            raise AgentBusy('另一个部署代理仍在运行，或控制锁不可用。') from None
        return self

    def __exit__(self, *args):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


class DeploymentAgent:
    def __init__(self, coordinator, database_targets, *, backup_adapter=None, restore_targets=None, restore_adapter=None,
                 activation_adapter=None, application_adapter=None,upgrade_catalog=None,upgrade_adapter=None,
                 upgrade_backup_preparer=None):
        self.coordinator = coordinator
        self.store, self.storage = coordinator.store, coordinator.storage
        self.targets = dict(database_targets)
        self._recovery_requests=None
        self.backup_adapter = backup_adapter
        self._backup_requests = None
        self._backup_resumes = None
        self.restore_targets, self.restore_adapter = restore_targets, restore_adapter
        self._restore_requests = None
        self._restore_resumes = None
        self._activation_adapter = activation_adapter
        self._restore_activations = None
        self._application_adapter = application_adapter
        self._upgrade_catalog,self._upgrade_adapter=upgrade_catalog,upgrade_adapter
        # Private preparation only. It is not a phase observer/recovery backend
        # and does not advertise executable upgrades through either Web entry.
        self._upgrade_backup_preparer=upgrade_backup_preparer
        self._upgrade_candidate_backend=None
        self._application_upgrades=None
        self._upgrade_workflow=None
        self._upgrade_cleanup_inspector=None

    def _cleanup_operations(self,*,write=False):
        queue=self.application_upgrades
        if queue is None:raise ValueError('此入口尚未配置原升级收尾。')
        if write:
            from .restored_upgrade_inspector import RestoredDeploymentInspector
            if (not isinstance(self._upgrade_cleanup_inspector,RestoredDeploymentInspector)
                    or self._upgrade_cleanup_inspector.coordinator is not queue.coordinator):
                raise ValueError('此入口尚未配置完整的收尾现场核对器。')
        return queue.compensation_cleanup

    def _installation(self,row):
        if row is not None and row.get('status')=='succeeded':
            from .installed_application_origin import installed_origin_status
            origin=installed_origin_status(self.coordinator,row['id'])
            if origin is not None:return {**row,'application_origin':origin}
        return row

    def _compensation_operations(self, *, write=False):
        queue=self.application_upgrades
        if queue is None:
            raise ValueError('此入口尚未配置原升级管理。')
        if write and (self._upgrade_workflow is None or self._upgrade_workflow.queue is not queue):
            raise ValueError('此入口尚未装配完整补偿执行链。')
        return queue.compensations

    @property
    def application_upgrades(self):
        if self._upgrade_catalog is None:return None
        if self._application_upgrades is None:
            from .application_upgrades import ApplicationUpgradeRequests
            from .backup_requests import BackupRequests
            import json
            import hmac
            # Initialize dependencies before any authority callback runs under
            # the shared SQLite transaction; never nest lazy store creation.
            restores=self.restore_requests if self.restore_adapter is not None else None
            from .upgrade_authority import UpgradeAuthority
            authority=UpgradeAuthority(self.coordinator)
            def authorize(db,version,actor,session,*,write):
                BackupRequests._bindings(actor,session)
                if version.restore_id is not None:
                    if restores is None:raise InstallConflict('此入口未配置原还原的维护权限。')
                    origin=restores._authenticated(db.execute('SELECT * FROM restore_request WHERE id=?',[version.restore_id]).fetchone())
                    target=json.loads(origin['target_doc']);source=json.loads(origin['source_doc'])
                    if (origin['installation_id']!=version.installation_id or target['deployment_id']!=version.deployment_id
                            or source['origin_installation_id']!=version.installation_id
                            or source['business_instance_id']!=version.business_instance_id
                            or origin['result_doc'] is None
                            or not hmac.compare_digest(origin['result_hash'] or '',restores._hash({
                                'input_hash':origin['input_hash'],'result_doc':origin['result_doc']}))):
                        raise InstallConflict('应用的原业务或物理部署不属于当前入口。')
                    # A separate destination has no local source-install row.
                    # Its authenticated completed restore is the local lineage;
                    # keep the original receipt intact rather than cloning it.
                    restores._checked_result(origin,json.loads(origin['result_doc']))
                else:
                    operation=db.execute("SELECT plan FROM operation WHERE id=? AND status='succeeded'",[version.installation_id]).fetchone()
                    if operation is None or json.loads(operation['plan']).get('instance_id')!=version.business_instance_id:
                        raise InstallConflict('应用不属于此部署入口的原安装。')
                if write:authority.require_binding(db,version,actor,session)
            self._application_upgrades=ApplicationUpgradeRequests(self.coordinator,self._upgrade_catalog,
                authorize=authorize,backend=self._upgrade_adapter)
            self._application_upgrades.authority=authority
            # Recovery inspection is independent of the still-unavailable
            # backup/upgrade executor. Installing this cannot enable upgrades.
            from .managed_restore import ManagedRestoreAdapter
            if self.restore_adapter is None or isinstance(self.restore_adapter,ManagedRestoreAdapter):
                from .restored_upgrade_inspector import RestoredNoExecutionInspector
                self._application_upgrades.no_execution_inspector=RestoredNoExecutionInspector(
                    self._application_upgrades,self.restore_resumes)
                from .upgrade_backup import UpgradeBackupProducer
                if isinstance(self._upgrade_backup_preparer,UpgradeBackupProducer):
                    from .managed_application_upgrade import ManagedApplicationUpgrade
                    from .upgrade_resources import restored_upgrade_deployment
                    self._upgrade_candidate_backend=ManagedApplicationUpgrade(self._upgrade_catalog,
                        lambda execution:restored_upgrade_deployment(execution,self.restore_resumes,self._upgrade_backup_preparer))
                    from .upgrade_reconciliation import RestoredUpgradeRecoveryInspector
                    from .upgrade_native_inspection import UpgradeNativeInspection
                    native=UpgradeNativeInspection(self._application_upgrades,
                        control_bytes=self._upgrade_backup_preparer.capacity.policy['control_peak_bytes'])
                    from .upgrade_business_inspection import UpgradeBusinessInspection
                    business=UpgradeBusinessInspection(self._application_upgrades,
                        control_bytes=self._upgrade_backup_preparer.capacity.policy['control_peak_bytes'])
                    self._application_upgrades.recoveries.inspector=RestoredUpgradeRecoveryInspector(
                        self._application_upgrades,self.restore_resumes,self._upgrade_backup_preparer,
                        native_inspection=native,business_inspection=business)
                    from .upgrade_continuation import UpgradeContinuation
                    self._application_upgrades.recoveries.continuation=UpgradeContinuation(
                        self._application_upgrades,self.restore_resumes,self._upgrade_backup_preparer)
                    from .upgrade_workflow import UpgradeWorkflow
                    self._upgrade_workflow=UpgradeWorkflow.from_deployment(
                        self._application_upgrades,self.restore_resumes,self._upgrade_backup_preparer)
                    from .restored_upgrade_inspector import RestoredDeploymentInspector
                    self._upgrade_cleanup_inspector=RestoredDeploymentInspector(self.restore_resumes,self._upgrade_catalog)
                    if self._upgrade_backup_preparer.storage is not None:
                        from .published_upgrade_cleanup import PublishedUpgradeCleanupDriver
                        self._application_upgrades.published_cleanup.driver=PublishedUpgradeCleanupDriver(
                            self._application_upgrades,self._upgrade_cleanup_inspector,self._upgrade_backup_preparer.storage)
                    # Default remains closed. The private loader may opt in to
                    # exact V1 version pairs only after all original-task
                    # recovery and cleanup components above are assembled.
        return self._application_upgrades

    @property
    def restore_activations(self):
        if self._restore_activations is None:
            from .restore_activation import RestoreActivationRequests
            if self._activation_adapter is None and self.restore_adapter is not None:
                from .managed_activation import ManagedActivationAdapter
                from .managed_restore import ManagedRestoreAdapter
                if isinstance(self.restore_adapter,ManagedRestoreAdapter):
                    self._activation_adapter = ManagedActivationAdapter(self.restore_adapter)
            self._restore_activations = RestoreActivationRequests(self.restore_requests,self._activation_adapter)
        return self._restore_activations

    @property
    def restore_resumes(self):
        if self._restore_resumes is None:
            from .restore_resume import RestoreResumeRequests
            if self._application_adapter is None:
                from .managed_restore import ManagedRestoreAdapter
                if isinstance(self.restore_adapter,ManagedRestoreAdapter):
                    from .managed_local_application import ManagedLocalApplication
                    self._application_adapter=ManagedLocalApplication(self.restore_adapter)
            self._restore_resumes=RestoreResumeRequests(self.restore_requests,activations=self.restore_activations,
                applications=self._application_adapter)
        return self._restore_resumes

    @property
    def restore_requests(self):
        if self._restore_requests is None:
            from .restore_requests import RestoreRequests
            from .restore_sources import RestoreSources
            from .restore_targets import RestoreTargets
            targets = self.restore_targets if self.restore_targets is not None else RestoreTargets(
                {}, source_instance=self.storage.target_instance)
            sources=getattr(self.restore_adapter,'sources',None)
            if sources is not None and self.restore_adapter.coordinator is not self.coordinator:
                raise ValueError('恢复来源与执行器必须属于同一目标控制器。')
            self._restore_requests = RestoreRequests(self.coordinator,
                sources if sources is not None else RestoreSources(self.backup_requests),targets,self.restore_adapter)
        return self._restore_requests

    @property
    def backup_resumes(self):
        if self._backup_resumes is None:
            from .backup_resume import BackupResumeRequests
            self._backup_resumes = BackupResumeRequests(self.backup_requests)
        return self._backup_resumes

    @property
    def backup_requests(self):
        if self._backup_requests is None:
            from .backup_requests import BackupRequests
            self._backup_requests = BackupRequests(self.coordinator, self.backup_adapter)
        return self._backup_requests

    @property
    def recovery_requests(self):
        if self._recovery_requests is None:
            # Keep the small pre-Django bootstrap import independent of the
            # full execution environment and its cryptography dependency.
            from .recovery_requests import RecoveryRequests
            self._recovery_requests=RecoveryRequests(self.coordinator)
        return self._recovery_requests

    def recovery_capability(self,operation_id):
        operation=self.store.get(operation_id)
        target=self.targets.get(operation['plan'].get('database_connection'),{})
        if target.get('kind')!='managed':
            return {'supported':False,'protocol':1,'asynchronous':True,'operation_id':operation_id,'reason':'adapter_unavailable'}
        return self.recovery_requests.capability(operation_id)

    def dispatch(self, method, values, *, peer_uid=None):
        if not isinstance(values, dict):
            raise ValueError('代理请求参数无效。')
        authority_methods={'upgrade_authority_redeem','upgrade_authority_binding','upgrade_authority_revoke',
                           'upgrade_authority_revoke_session'}
        if method in authority_methods:
            fields={'actor_hint','session_hint'}|({'token'} if method.endswith('redeem') else
                set() if method.endswith('revoke_session') else {'grant_id'})
            if (set(values)!=fields and not (method.endswith('revoke_session')
                    and set(values)==fields|{'ticket_hashes'})):
                raise ValueError('维护凭据请求字段无效。')
            if 'ticket_hashes' in values and not isinstance(values['ticket_hashes'],list):
                raise ValueError('待撤销凭据摘要批次无效。')
            if type(peer_uid) is not int or not 0<=peer_uid<2**31:
                raise PermissionError('维护凭据操作需要认证的本机客户端。')
            queue=self.application_upgrades
            if queue is None or queue.authority is None:raise ValueError('Root维护授权尚未配置。')
            authority=queue.authority
            if method.endswith('revoke_session'):
                return authority.revoke_client_session(client_uid=peer_uid,
                    actor_hint=values['actor_hint'],session_hint=values['session_hint'],
                    ticket_hashes=values.get('ticket_hashes'))
            if method.endswith('redeem'):
                return authority.redeem(values['token'],client_uid=peer_uid,
                    actor_hint=values['actor_hint'],session_hint=values['session_hint'])
            action=authority.binding if method.endswith('binding') else authority.revoke_client
            return action(values['grant_id'],client_uid=peer_uid,
                actor_hint=values['actor_hint'],session_hint=values['session_hint'])
        if method == 'catalog' and not values:
            upgrades=self.application_upgrades
            return {'control_protocol': PROTOCOL_VERSION, 'instance_id': self.storage.target_instance,
                    'application_upgrade_cleanup_control':{'protocol':1,'asynchronous':True,
                        'configured':upgrades is not None,
                        'execution_ready':upgrades is not None and upgrades.published_cleanup.driver is not None},
                    'application_upgrade_retry_control':{'protocol':1,'asynchronous':True,'configured':upgrades is not None},
                    'application_upgrade_control': {'protocol':1,'asynchronous':True,
                        'configured':self._upgrade_catalog is not None,
                        'execution_ready':self._upgrade_catalog is not None and self._upgrade_adapter is not None,
                        'actions':['create'] if self._upgrade_catalog is not None and self._upgrade_adapter is not None else []},
                    'application_upgrade_review_control':{'protocol':1,'asynchronous':True,
                        'configured':self._upgrade_catalog is not None},
                    'application_upgrade_recovery_control':{'protocol':1,'asynchronous':True,
                        'configured':self._upgrade_catalog is not None and (
                            self._upgrade_backup_preparer is not None or self._application_upgrades is not None
                            and self._application_upgrades.recoveries.inspector is not None)},
                    'application_compensation_cleanup_control':{'protocol':2,'asynchronous':True,
                        'configured':self._upgrade_catalog is not None,
                        'execution_ready':self._upgrade_cleanup_inspector is not None},
                    'application_compensation_control':{'protocol':2,'asynchronous':True,
                        'configured':self._upgrade_catalog is not None,
                        'execution_ready':self._upgrade_workflow is not None},
                    'capacity_control':({'enabled':True,'protocol':1,**self.coordinator.capacity.summary()}
                        if self.coordinator.capacity is not None else {'enabled':False,'protocol':1}),
                    'recovery_control':{'protocol':1,'asynchronous':True},
                    'backup_control': {'protocol': 1, 'asynchronous': True,
                                       'configured': self.backup_adapter is not None,
                                       'actions': ['create'] + (['resume-created'] if callable(
                                           getattr(self.backup_adapter, 'resume_created', None)) else [])},
                    'restore_control': {'protocol': 1, 'asynchronous': True,
                        'reference':(self.restore_adapter.sources.reference() if self.restore_adapter is not None
                            and callable(getattr(getattr(self.restore_adapter,'sources',None),'reference',None)) else None),
                        'configured': self.restore_targets is not None and bool(self.restore_targets.rows),
                        'execution_ready': self.restore_adapter is not None,
                        'actions': (['create'] if self.restore_adapter is not None else [])+
                            (['reconcile-original'] if callable(getattr(self.restore_adapter,'reconcile_original',None)) else [])+
                            (['activate-local','reconcile-activation'] if self.restore_activations.adapter is not None else []),
                        'targets': self.restore_targets.catalog() if self.restore_targets is not None else []},
                    'completed_installation': self._installation(self.store.completed()),
                    'active_installation':self.store.active(),
                    'roots': {key: str(value) for key, value in self.storage.roots.items()},
                    'releases': [{'digest': value.digest, 'version': value.version, 'root': str(value.root),
                                  'required_bytes': value.required_bytes} for value in self.coordinator.releases.values()],
                    'connections': {key: {'kind': value.get('kind', 'external'), 'label': value['label'],
                        **({'public_url':value['network_policy']['public_url']} if value.get('network_policy') else {})}
                                    for key, value in self.targets.items()}}
        if method == 'inventory' and not values:
            return [asdict(row) for row in self.storage.inventory()]
        if method == 'preflight' and set(values) == {'snapshot', 'required_bytes'}:
            return asdict(self.storage.preflight(StorageSnapshot(**values['snapshot']), required_bytes=values['required_bytes']))
        if method == 'operation' and set(values) == {'id'}:
            return self._installation(self.store.get(values['id']))
        if method == 'request' and set(values) == {'request_key'}:
            return self._installation(self.store.by_request_key(values['request_key']))
        if method == 'backup_capability' and set(values) == {'installation_id'}:
            return self.backup_requests.capability(values['installation_id'])
        binding={'actor_digest','session_digest'}
        if method=='application_compensation_status' and set(values)==binding|{'original_id','deployment_id'}:
            from .compensation_status import CompensationStatus
            operations=self._compensation_operations()
            return CompensationStatus(operations.queue,
                ready=self._upgrade_workflow is not None and self._upgrade_workflow.queue is operations.queue,
                cleanup_ready=self._upgrade_cleanup_inspector is not None).read(values['original_id'],values['deployment_id'],
                    **{key:values[key] for key in binding})
        if method=='application_compensation_key' and set(values)==binding|{'request_key','original_id','deployment_id'}:
            return self._compensation_operations().by_key(values['request_key'],values['original_id'],values['deployment_id'],
                **{key:values[key] for key in binding})
        if method in ('application_upgrade_cleanup_status','application_upgrade_cleanup_key','application_upgrade_cleanup_submit'):
            fields=binding|{'upgrade_id','deployment_id'}
            if method.endswith('_key'):fields|={'request_key'}
            if method.endswith('_submit'):fields|={'request_key','expected_epoch','confirmation'}
            if set(values)!=fields or self.application_upgrades is None:raise ValueError('发布收尾字段或配置无效。')
            cleanup=self.application_upgrades.published_cleanup
            args={key:values[key] for key in binding}
            if method.endswith('_status'):return cleanup.status(values['upgrade_id'],values['deployment_id'],**args)
            if method.endswith('_key'):return cleanup.by_key(values['request_key'],values['upgrade_id'],values['deployment_id'],**args)
            return cleanup.submit(values['request_key'],values['upgrade_id'],values['deployment_id'],
                expected_epoch=values['expected_epoch'],confirmation=values['confirmation'],**args)
        if method=='application_compensation_grant_key' and set(values)==binding|{'request_key','operation_id'}:
            return self._compensation_operations().grant_by_key(values['request_key'],values['operation_id'],
                **{key:values[key] for key in binding})
        if method=='application_compensation_cleanup_submit' and set(values)==binding|{
                'request_key','operation_id','expected_epoch','confirmation'}:
            return self._cleanup_operations(write=True).submit(values['request_key'],values['operation_id'],
                **{key:values[key] for key in binding|{'expected_epoch','confirmation'}})
        if method=='application_compensation_cleanup_key' and set(values)==binding|{'request_key','operation_id'}:
            return self._cleanup_operations().by_key(values['request_key'],values['operation_id'],
                **{key:values[key] for key in binding})
        if method=='application_compensation_cleanup_record' and set(values)==binding|{'request_id'}:
            return self._cleanup_operations().get(values['request_id'],**{key:values[key] for key in binding})
        compensation_fields=binding|{'request_key','original_id','deployment_id','expected_epoch','confirmation'}
        if method=='application_compensation_propose' and set(values)==compensation_fields:
            return self._compensation_operations(write=True).propose(values['request_key'],values['original_id'],
                values['deployment_id'],values['expected_epoch'],
                **{key:values[key] for key in binding|{'confirmation'}})
        if method=='application_compensation_authorize' and set(values)==binding|{'request_key','operation_id','expected_epoch','confirmation'}:
            return self._compensation_operations(write=True).authorize(values['request_key'],values['operation_id'],values['expected_epoch'],
                **{key:values[key] for key in binding|{'confirmation'}})
        if method in ('application_compensation_operation','application_compensation_epoch') and set(values)==binding|{'operation_id'}:
            operations=self._compensation_operations()
            action=operations.get if method.endswith('operation') else operations.maintenance_epoch
            return action(values['operation_id'],**{key:values[key] for key in binding})
        if method=='application_compensation_grant' and set(values)==binding|{'grant_id'}:
            return self._compensation_operations().grant(values['grant_id'],**{key:values[key] for key in binding})
        if method=='application_upgrade_catalog' and set(values)==binding|{'deployment_id'}:
            queue=self.application_upgrades
            return queue.catalog_for(**values) if queue is not None else {'supported':False,'versions':[]}
        upgrade_fields=binding|{'request_key','deployment_id','target_release','expected_head','confirmation'}
        if method=='application_upgrade_submit' and set(values) in (upgrade_fields,upgrade_fields|{'mode','reverts'}):
            if self.application_upgrades is None:raise ValueError('此部署入口尚未配置批准的运行版本。')
            return self.application_upgrades.submit(**values)
        retry_fields=upgrade_fields|{'retry_of','expected_retry_epoch'}
        if method=='application_upgrade_retry_capability' and set(values)==binding|{'id','deployment_id'}:
            if self.application_upgrades is None:raise ValueError('此部署入口尚未配置原升级管理。')
            return self.application_upgrades.retry_capability(values['id'],values['deployment_id'],
                **{key:values[key] for key in binding})
        if method=='application_upgrade_retry' and set(values) in (retry_fields,retry_fields|{'mode','reverts'}):
            if self.application_upgrades is None or not isinstance(values['retry_of'],str):
                raise ValueError('前检重试需要已配置的原部署及准确原请求。')
            return self.application_upgrades.submit(**values)
        if method=='application_upgrade_request' and set(values)==binding|{'id'}:
            if self.application_upgrades is None:raise ValueError('此部署入口尚未配置升级管理。')
            return self.application_upgrades.get(values['id'],**{key:values[key] for key in binding})
        if method=='application_upgrade_key' and set(values)==binding|{'request_key'}:
            if self.application_upgrades is None:raise ValueError('此部署入口尚未配置升级管理。')
            return self.application_upgrades.by_key(**values)
        if method=='application_upgrade_record' and set(values)==binding|{'id','deployment_id'}:
            if self.application_upgrades is None:raise ValueError('此部署入口尚未配置升级管理。')
            return self.application_upgrades.record(values['id'],values['deployment_id'],**{key:values[key] for key in binding})
        if method=='application_upgrade_records' and set(values)==binding|{'deployment_id','cursor'}:
            if self.application_upgrades is None:raise ValueError('此部署入口尚未配置升级管理。')
            return self.application_upgrades.records(**values)
        review_context=binding|{'upgrade_id','deployment_id'}
        if method in ('application_upgrade_recovery_capability','application_upgrade_recovery_latest') and set(values)==review_context:
            if self.application_upgrades is None:raise ValueError('此入口尚未配置原升级恢复。')
            recoveries=self.application_upgrades.recoveries
            return (recoveries.capability if method.endswith('capability') else recoveries.latest)(**values)
        if method=='application_upgrade_recovery_submit' and set(values)==review_context|{'request_key','expected_epoch','confirmation','action'}:
            if self.application_upgrades is None:raise ValueError('此入口尚未配置原升级恢复。')
            return self.application_upgrades.recoveries.submit(**values)
        if method=='application_upgrade_recovery_key' and set(values)==binding|{'request_key'}:
            if self.application_upgrades is None:raise ValueError('此入口尚未配置原升级恢复。')
            return self.application_upgrades.recoveries.by_key(**values)
        if method=='application_upgrade_recovery_record' and set(values)==binding|{'id','deployment_id'}:
            if self.application_upgrades is None:raise ValueError('此入口尚未配置原升级恢复。')
            return self.application_upgrades.recoveries.record(values['id'],values['deployment_id'],
                **{key:values[key] for key in binding})
        if method in ('application_upgrade_review_capability','application_upgrade_review_latest') and set(values)==review_context:
            if self.application_upgrades is None:raise ValueError('此入口尚未配置原升级核对。')
            reviews=self.application_upgrades.reviews
            return (reviews.capability if method.endswith('capability') else reviews.latest)(**values)
        if method=='application_upgrade_review_submit' and set(values)==review_context|{'request_key','expected_epoch','confirmation'}:
            if self.application_upgrades is None:raise ValueError('此入口尚未配置原升级核对。')
            return self.application_upgrades.reviews.submit(**values)
        if method=='application_upgrade_review_key' and set(values)==binding|{'request_key'}:
            if self.application_upgrades is None:raise ValueError('此入口尚未配置原升级核对。')
            return self.application_upgrades.reviews.by_key(**values)
        if method=='application_upgrade_review_record' and set(values)==binding|{'id','deployment_id'}:
            if self.application_upgrades is None:raise ValueError('此入口尚未配置原升级核对。')
            return self.application_upgrades.reviews.record(values['id'],values['deployment_id'],
                **{key:values[key] for key in binding})
        if method=='restore_start_local_app' and set(values)==binding|{'id','installation_id','expected_epoch','request_key','confirmation'}:
            return self.restore_resumes.submit(values['request_key'],values['id'],action='start_local',
                **{key:values[key] for key in binding|{'installation_id','expected_epoch','confirmation'}})
        if method=='restore_activation_capability' and set(values)==binding|{'restore_id','installation_id'}:
            result=self.restore_activations.capability(**values)
            local=self.restore_resumes.application_capability(**values)
            return {**result,'application_supported':local['supported'],'application_url':local['url']}
        if method=='restore_activate_local' and set(values)==binding|{'restore_id','installation_id','expected_epoch','request_key','confirmation'}:
            return self.restore_activations.submit(**values)
        if method=='restore_activation_key' and set(values)==binding|{'request_key'}:
            return self.restore_activations.by_key(**values)
        if method=='restore_activation_request' and set(values)==binding|{'id'}:
            return self.restore_activations.get(values['id'],**{key:values[key] for key in binding})
        if method=='restore_activation_latest' and set(values)==binding|{'restore_id','installation_id'}:
            return self.restore_activations.latest(**values)
        if method=='restore_reconcile_activation' and set(values)==binding|{'id','installation_id','expected_epoch','request_key','confirmation'}:
            return self.restore_resumes.submit(values['request_key'],values['id'],action='reconcile_activation',
                **{key:values[key] for key in binding|{'installation_id','expected_epoch','confirmation'}})
        if method=='restore_reconcile_original' and set(values)==binding|{'id','installation_id','expected_epoch','request_key','confirmation'}:
            return self.restore_resumes.submit(values['request_key'],values['id'],action='reconcile_original',
                **{key:values[key] for key in binding|{'confirmation','installation_id','expected_epoch'}})
        if method=='restore_resume_record' and set(values)==binding|{'id','installation_id'}:
            return self.restore_resumes.record(values['id'],values['installation_id'],**{key:values[key] for key in binding})
        if method=='restore_resume_latest' and set(values)==binding|{'restore_id','installation_id'}:
            return self.restore_resumes.latest(values['restore_id'],values['installation_id'],**{key:values[key] for key in binding})
        if method=='restore_recover_finished' and set(values)==binding|{'id','request_key','confirmation'}:
            return self.restore_resumes.submit(values['request_key'],values['id'],action='recover_finished',
                **{key:values[key] for key in binding|{'confirmation'}})
        if method=='restore_resume_created' and set(values)==binding|{'id','request_key','confirmation'}:
            return self.restore_resumes.submit(values['request_key'],values['id'],
                **{key:values[key] for key in binding|{'confirmation'}})
        if method=='restore_resume_request' and set(values)==binding|{'id'}:
            return self.restore_resumes.get(values['id'],**{key:values[key] for key in binding})
        if method=='restore_resume_key' and set(values)==binding|{'request_key'}:
            return self.restore_resumes.by_key(**values)
        if method=='restore_reconcile_verified' and set(values)==binding|{'id','expected_epoch','confirmation'}:
            return self.restore_requests.reconcile_verified(values['id'],
                **{key:value for key,value in values.items() if key!='id'})
        if method == 'restore_capability' and set(values) == {'source_backup_id'}:
            return self.restore_requests.capability(values['source_backup_id'])
        if method == 'restore_create' and set(values) == binding | {'request_key','source_backup_id','target_id'}:
            return self.restore_requests.submit(**values)
        if method == 'restore_request' and set(values) == binding | {'id'}:
            return self.restore_requests.get(values['id'], **{key:values[key] for key in binding})
        if method == 'restore_request_key' and set(values) == binding | {'request_key'}:
            return self.restore_requests.by_key(**values)
        if method == 'restore_record' and set(values) == binding | {'installation_id','id'}:
            return self.restore_requests.record(values['id'],values['installation_id'],**{key:values[key] for key in binding})
        if method == 'restore_records' and set(values) == binding | {'installation_id','cursor'}:
            return self.restore_requests.records(**values)
        if method == 'backup_records' and set(values) == binding | {'installation_id','cursor'}:
            return self.backup_requests.records(values['installation_id'],cursor=values['cursor'],
                **{key:values[key] for key in binding})
        if method == 'backup_record' and set(values) == binding | {'installation_id','id'}:
            return self.backup_requests.record(values['id'],values['installation_id'],
                **{key:values[key] for key in binding})
        if method == 'backup_create' and set(values) == binding | {'request_key', 'installation_id'}:
            return self.backup_requests.submit(**values)
        if method == 'backup_request' and set(values) == binding | {'id'}:
            return self.backup_requests.get(values['id'], **{key: values[key] for key in binding})
        if method == 'backup_request_key' and set(values) == binding | {'request_key'}:
            return self.backup_requests.by_key(**values)
        if method == 'backup_resume_created' and set(values) == binding | {'id', 'confirmation'}:
            raise ValueError('继续请求需要独立幂等标识，仅允许异步提交。')
        if method == 'backup_resume_created' and set(values) == binding | {'id','request_key','confirmation'}:
            return self.backup_resumes.submit(values['request_key'],values['id'],
                **{key:values[key] for key in binding | {'confirmation'}})
        if method == 'backup_resume_request' and set(values) == binding | {'id'}:
            return self.backup_resumes.get(values['id'],**{key:values[key] for key in binding})
        if method == 'backup_resume_key' and set(values) == binding | {'request_key'}:
            return self.backup_resumes.by_key(**values)
        if method=='recovery_capability' and set(values)=={'operation_id'}:
            return self.recovery_capability(values['operation_id'])
        binding={'actor_digest','session_digest'}
        if method=='recovery_review' and set(values)==binding|{'request_key','operation_id'}:
            if not self.recovery_capability(values['operation_id'])['supported']:
                # Idempotent historical readback is available separately; do
                # not offer a new review for an unsupported adapter/state.
                previous=self.recovery_requests.by_key(values['request_key'],**{key:values[key] for key in binding})
                if previous is None:raise ValueError('原任务或适配器不支持恢复核对。')
            return self.recovery_requests.submit_review(**values)
        if method=='recovery_confirm' and set(values)==binding|{'request_key','review_id','token'}:
            return self.recovery_requests.submit_confirm(**values)
        if method in ('recovery_request','recovery_retry') and set(values)==binding|{'id'}:
            action=self.recovery_requests.get if method=='recovery_request' else self.recovery_requests.retry
            return action(values['id'],**{key:values[key] for key in binding})
        if method=='recovery_request_key' and set(values)==binding|{'request_key'}:
            return self.recovery_requests.by_key(**values)
        if method == 'queue' and set(values) == {'request_key', 'plan', 'initialization'}:
            plan = values['plan']
            if not isinstance(plan, dict):
                raise ValueError('安装计划无效。')
            release = self.coordinator.releases.get(plan.get('release_digest'))
            target = self.targets.get(plan.get('database_connection'))
            names = {'program', 'media', 'temporary', 'backup'} | ({'database'} if plan.get('database_mode') == 'managed' else set())
            selections = plan.get('storage', {})
            if (release is None or target is None or plan.get('database_mode') != target.get('kind', 'external')
                    or not isinstance(selections, dict) or set(selections) != names
                    or any(key not in self.storage.roots for key in selections.values())
                    or not release.root.is_relative_to(self.storage.roots[selections['program']])):
                raise ValueError('安装计划不属于代理批准的发行物、部署方式或存储范围。')
            for selected in set(selections.values()):
                self.storage.preflight(self.storage.discover(selected), required_bytes=release.required_bytes)
            approved=target.get('network_policy',{}).get('public_url')
            if 'public_url' in plan and plan['public_url']!=approved:
                raise ValueError('安装访问地址必须来自部署管理员批准的策略。')
            if approved:plan={**plan,'public_url':approved}
            return self.coordinator.queue(values['request_key'], plan, values['initialization'])
        # There is deliberately no RPC to run commands, choose images, decrypt
        # vault values, replace the catalog or claim/execute a queued operation.
        raise ValueError('未开放的部署代理方法。')

    def run_next(self):
        if self.application_upgrades is not None:
            cleaned=self.application_upgrades.published_cleanup.run_next()
            if cleaned is not None:return cleaned
            if self._upgrade_cleanup_inspector is not None:
                cleaned=self.application_upgrades.compensation_cleanup.run_next(self._upgrade_cleanup_inspector)
                if cleaned is not None:return cleaned
            reviewed=self.application_upgrades.reviews.run_next()
            if reviewed is not None:return reviewed
            recovered=self.application_upgrades.recoveries.run_next()
            if recovered is not None:return recovered
            if self._upgrade_workflow is not None:
                compensated=self._upgrade_workflow.run_next()
                if compensated is not None:return compensated
            upgraded=self.application_upgrades.run_next()
            if upgraded is not None:return upgraded
        activation=self.restore_activations.run_next()
        if activation is not None:return activation
        restored_resume=self.restore_resumes.run_next()
        if restored_resume is not None:return restored_resume
        resumed = self.backup_resumes.run_next()
        if resumed is not None:
            return resumed
        backup = self.backup_requests.run_next()
        if backup is not None:
            return backup
        restored = self.restore_requests.run_next()
        if restored is not None:
            return restored
        recovery=self.recovery_requests.run_next()
        if recovery is not None:return recovery
        queued = self.store.next_queued()
        if queued is None:
            return None
        try:
            result=self.coordinator.run_next()
            backend=self.coordinator.backends.get(result['id'])
            release=self.coordinator.releases.get(result.get('plan',{}).get('release_digest'))
            from .managed_backend import ManagedServiceBackend
            from .release import INSTALL_FENCE_CAPABILITY,INSTALL_RECEIPT_CAPABILITY
            if (result.get('status')=='succeeded' and isinstance(backend,ManagedServiceBackend)
                    and {INSTALL_FENCE_CAPABILITY,INSTALL_RECEIPT_CAPABILITY}<=set(getattr(release,'capabilities',()))):
                from .installed_application_origin import capture_installed_origin
                capture_installed_origin(self.coordinator,result['id'],backend)
            return self._installation(result)
        except Exception:
            # Executor failures have already entered recovery. Preparation or
            # decryption failures before claim must not busy-loop indefinitely.
            self.store.fail_queued(queued['id'])
            return self.store.get(queued['id'])
