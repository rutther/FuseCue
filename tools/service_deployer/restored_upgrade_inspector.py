"""Compose real stable restored resources for a zero-execution worker review.

This is not an upgrade admission or a stopped/partly upgraded-state inspector.
Published generations include authenticated retired app/backup/native contracts.
No resource is adopted or recreated.
"""
from dataclasses import dataclass,field
import json

from .application_versions import ApplicationVersion,ApplicationVersions
from .application_version_origin import restored_application_provenance
from .coordinator import OperationPermit
from .current_deployment import current_deployment_components as current_restored_components,installed_provenance
from .deployment_inventory import DeploymentContainerInventory
from .execution_resources import directory_identity
from .local_application import LocalApplication
from .managed_application_upgrade import ManagedApplicationUpgrade
from .managed_local_application import _job
from .restore_completion import _application_snapshot,verify_current_application_state
from .restore_resume import RestoreResumeRequests
from .retained_activation import inspect_retained_activation
from .state import InstallConflict
from .upgrade_catalog import ApprovedServiceRuntimes


@dataclass(frozen=True)
class RestoredResourceObservation:
    head_fingerprint:str
    components:object=field(repr=False)
    activation:object=field(repr=False)
    inventory:object=field(repr=False)
    execution_ready:bool=field(default=False,init=False)


class RestoredDeploymentInspector:
    def __init__(self,resumes,catalog):
        if not isinstance(resumes,RestoreResumeRequests) or not isinstance(catalog,ApprovedServiceRuntimes):
            raise ValueError('恢复资源检查需要原队列和批准运行目录。')
        self.resumes,self.catalog=resumes,catalog
        self.coordinator=resumes.restores.coordinator;self.store=resumes.restores.store

    def _activation(self,components,permit):
        if components.version.restore_id is None:return None
        resumes=self.resumes
        with self.store._write() as db:
            row=resumes._authenticated(db.execute('SELECT * FROM restore_resume_request WHERE id=?',
                [components.origin.initial_version.application_request_id]).fetchone())
            activation=_job(resumes,row)['activation']
        release,runtime=self.catalog._pair(components.origin.initial_version.release_digest)
        historical=ManagedApplicationUpgrade._service(components.service,release,runtime)
        return inspect_retained_activation(resumes.activations,activation['id'],historical,
            components.paths['recovery'],permit=permit)

    def inspect(self,version,*,permit):
        return self._inspect(version,permit=permit)

    def inspect_stopped(self,version,*,permit):
        """Private published-cleanup phase: exact current CID is stopped.

        Retains the complete native, recipe, historical and inventory checks;
        only the current application's running/health requirement changes.
        Callers must separately authenticate their durable stop intent.
        """
        return self._inspect(version,permit=permit,stopped=True)

    def inspect_business_discovery(self,version,*,permit,candidates):
        from .published_business_steps import business_step
        from .application_versions import _digest
        if (not isinstance(candidates,dict) or not 1<=len(candidates)<=128
                or any(business_step(name) is None or not _digest(identity) for name,identity in candidates.items())
                or len(set(candidates.values()))!=len(candidates)):
            raise ValueError('业务发现需要有限的原步骤及互不重复的候选CID。')
        return self._inspect(version,permit=permit,business_candidates=dict(candidates))

    def inspect_compensation_business_discovery(self,version,*,permit,candidates):
        from .application_versions import _digest
        from .backup_requests import _identity
        if (not isinstance(candidates,dict) or not 1<=len(candidates)<=128
                or any(not isinstance(key,tuple) or len(key)!=2 or key[1] not in ('restore','inspect')
                    or not _digest(identity) for key,identity in candidates.items())
                or len(set(candidates.values()))!=len(candidates)):
            raise ValueError('补偿业务发现需要有界原写入者和明确候选CID。')
        for writer,action in candidates:_identity(writer)
        return self._inspect(version,permit=permit,compensation_business_candidates=dict(candidates))

    def _inspect(self,version,*,permit,business_candidates=None,compensation_business_candidates=None,stopped=False):
        if (not isinstance(version,ApplicationVersion)
                or not isinstance(permit,OperationPermit) or permit.coordinator is not self.coordinator):
            raise ValueError('实际恢复资源核对需要当前版本和同一部署互斥授权。')
        permit.check(self.store)
        versions=ApplicationVersions(self.coordinator);head=versions.head(version.deployment_id)
        if head is None or head['version']!=json.loads(version.document()):
            raise InstallConflict('当前应用指针已变化，未核对旧实例。')
        if business_candidates and compensation_business_candidates:raise ValueError('业务发现必须区分普通与补偿原任务。')
        candidates=business_candidates or compensation_business_candidates
        from .current_deployment import retained_deployment_components
        resolve=retained_deployment_components if stopped else current_restored_components
        components=resolve(self.resumes,self.catalog,version,permit=permit,
            **({'extra_container_ids':tuple(sorted(candidates.values()))} if candidates else {}))
        if components.version!=version:raise InstallConflict('当前资源解析返回了其他版本。')
        activation=self._activation(components,permit)
        retained=None
        from .retained_prepared_aborts import has_prepared_aborts
        if version.sequence or has_prepared_aborts(self.store,version.deployment_id):
            from .retained_upgrades import inspect_retained_upgrades
            retained=inspect_retained_upgrades(self.coordinator,self.catalog,components,permit=permit,
                **({'business_candidates':business_candidates} if business_candidates else {}),
                **({'compensation_business_candidates':compensation_business_candidates} if compensation_business_candidates else {}))
        states={version.container_id:('exited',False) if stopped else ('running',True),components.database_id:('running',True)}
        names={components.service.name,components.database.name}
        if activation is not None:
            states[activation.container_id]=('exited',False);names.add(activation.name)
        if len(states)!=(3 if activation is not None else 2) or (retained is not None and set(states)&set(retained.states)):
            raise InstallConflict('原应用、数据库、启用任务或保留历史身份重复。')
        paths=set(str(path) for path in components.paths.values())
        if retained is not None:
            states.update(retained.states);names.update(retained.names);paths.update(retained.paths)
        expected=frozenset(states)
        identities={name:directory_identity(path) for name,path in components.paths.items()}
        inventory=DeploymentContainerInventory(components.service,deployment_id=version.deployment_id,
            network_name=components.service.network,network_id=version.network_id,protected_paths=tuple(sorted(paths)),
            expected_ids=expected,namespace_refs=frozenset((*expected,*names)),
            loopback_port=version.loopback_port,key=self.coordinator.key).observe()
        if (len(inventory.containers)!=len(states) or {row.container_id for row in inventory.containers}!=expected
                or any((row.status,row.running)!=states[row.container_id] for row in inventory.containers)):
            raise InstallConflict('存在未认证的额外资源，或原资源状态变化，不能证明未执行。')
        # Inventory has two observations, but does not prove native DB state.
        # Check exact current app, immutable origin and native head again after
        # the full host scan rather than treating discovery as authorization.
        actual=LocalApplication(components.service).inspect(components.environments['runtime'])
        if (actual is None or actual['Id']!=version.container_id
                or (actual['State'].get('Status'),actual['State'].get('Running'))!=states[version.container_id]
                or stopped and actual['State'].get('Pid')!=0
                or not stopped and components.service.health(container_id=version.container_id)!={'status':'ready',
                    'instance_id':version.business_instance_id,'release_digest':version.release_digest}):
            raise InstallConflict('全清单核对期间当前应用身份或健康发生变化。')
        fingerprint=_application_snapshot(components.database,components.database_id,components.values,native=True).get('initialization_fingerprint')
        origin=(restored_application_provenance(self.resumes,version,fingerprint,permit=permit)
            if version.restore_id is not None else installed_provenance(self.resumes,components,fingerprint,permit=permit))
        if origin!=components.origin:
            raise InstallConflict('全清单核对期间原初始化身份发生变化。')
        verify_current_application_state(components.database,components.database_id,components.values,
            version,components.paths['media'],fingerprint,
            **({'allow_uninitialized_media':True} if version.restore_id is None else {}))
        if version.restore_id is not None:
            from .backup_requests import _encoded
            import hashlib
            self.resumes.restores.adapter.targets.verify_owned(components.origin.target,
                reattachment=(self.coordinator,version.restore_id,hashlib.sha256(_encoded(components.origin.target)).hexdigest()))
        if identities!={name:directory_identity(path) for name,path in components.paths.items()}:
            raise InstallConflict('全清单核对期间原目录已被替换。')
        permit.check(self.store)
        if retained is not None:retained.check(permit=permit)
        if versions.head(version.deployment_id)!=head:raise InstallConflict('全清单核对期间当前版本已变化。')
        return RestoredResourceObservation(head['fingerprint'],components,activation,inventory)


class RestoredNoExecutionInspector:
    def __init__(self,queue,resumes):
        from .application_upgrades import ApplicationUpgradeRequests
        if (not isinstance(queue,ApplicationUpgradeRequests) or not isinstance(resumes,RestoreResumeRequests)
                or resumes.restores.coordinator is not queue.coordinator):
            raise ValueError('未执行检查器需要同一原升级和恢复控制器。')
        self.queue=queue;self.resources=RestoredDeploymentInspector(resumes,queue.catalog)

    def __call__(self,version,row,*,permit):
        q=self.queue
        if (not isinstance(version,ApplicationVersion) or not isinstance(row,dict)
                or not isinstance(permit,OperationPermit) or permit.coordinator is not q.coordinator):
            raise ValueError('未执行核对不能使用未认证版本、请求或执行授权。')
        permit.check(q.store)
        with q.store._write() as db:
            saved=q._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[row.get('id')]).fetchone())
            head=q._head(db,version.deployment_id)
            if (saved!=row or saved['status']!='needs_recovery' or saved['root_epoch'] is None
                    or saved['expected_head']!=head['fingerprint'] or saved['deployment_id']!=version.deployment_id
                    or head['version']!=json.loads(version.document())):
                raise InstallConflict('原升级请求或当前版本不再匹配未执行核对。')
            q.no_execution._clean(db,saved,version)
        proof=self.resources.inspect(version,permit=permit)
        with q.store._write() as db:
            if (q._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[row['id']]).fetchone())!=saved
                    or q._head(db,version.deployment_id)!=head or proof.head_fingerprint!=head['fingerprint']):
                raise InstallConflict('原请求或版本在实际资源检查期间变化。')
            q.no_execution._clean(db,saved,version)
        permit.check(q.store)
        return {'head_fingerprint':head['fingerprint'],'container_id':version.container_id,
            'release_digest':version.release_digest,'native_epoch':version.pg_epoch,'resources_unchanged':True}
