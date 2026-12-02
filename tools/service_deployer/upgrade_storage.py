"""Private current-deployment storage for the fixed upgrade backup producer.

The current resource resolver authenticates provenance and the actual PG/app.
This layer binds those retained physical roots and one administrator-approved
backup destination. Resolving paths is readonly, never a capacity reservation,
an empty-target admission, a backup proof or permission to stop an application.
"""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re

from .application_upgrades import UpgradeExecution
from .application_version_origin import RestoredApplicationOrigin
from .application_versions import ApplicationVersions
from .coordinator import OperationPermit
from .current_restored_application import CurrentDeploymentComponents,RetainedDeploymentComponents
from .restore_targets import _trusted_root
from .storage import StorageRegistry,_checked_directory
from .upgrade_capacity import validate_upgrade_budget


def _identity(sample):
    return {key:getattr(sample,key) for key in ('device','inode','mount_id')}


def _origin_matches(context):
    from .current_installed_application import InstalledApplicationOrigin
    return (isinstance(context.origin,InstalledApplicationOrigin) if context.version.restore_id is None
        else isinstance(context.origin,RestoredApplicationOrigin))


class UpgradeBackupStorage:
    def __init__(self,coordinator,policy):
        if (not isinstance(policy,dict) or set(policy)!={'backup_target','backup_identity','budget'}
                or not isinstance(policy['backup_target'],str)
                or not isinstance(coordinator.storage,StorageRegistry)
                or policy['backup_target'] not in coordinator.storage.roots
                or coordinator.capacity is None):
            raise ValueError('升级备份需要私有批准的存储目标、身份及共享容量。')
        identity=policy['backup_identity']
        if (not isinstance(identity,dict) or set(identity)!={'device','inode','mount_id'}
                or type(identity['device']) is not int or identity['device']<0
                or type(identity['inode']) is not int or identity['inode']<1
                or not isinstance(identity['mount_id'],str)
                or not (identity['mount_id']=='' or re.fullmatch('h2:[a-f0-9]{64}',identity['mount_id']))):
            raise ValueError('升级备份磁盘身份必须明确且不能由路径同名替代。')
        self.coordinator=coordinator
        self._policy=deepcopy(policy)
        self.budget=validate_upgrade_budget(policy['budget'])
        self._backup_root=coordinator.storage.roots[policy['backup_target']]

    def registry(self,execution,context):
        if (not isinstance(execution,UpgradeExecution)
                or execution.queue.coordinator is not self.coordinator
                or not isinstance(context,CurrentDeploymentComponents)
                or context.version!=execution.original):
            raise ValueError('升级存储只接受同一原执行器的可信当前部署上下文。')
        execution.check()
        result=self.observe(context,permit=execution.permit)
        execution.check()
        return result

    def observe(self,context,*,permit):
        """Private preflight without queuing an upgrade or acquiring a claim."""
        if (not isinstance(context,CurrentDeploymentComponents)
                or not _origin_matches(context)
                or not isinstance(permit,OperationPermit) or permit.coordinator is not self.coordinator):
            raise ValueError('只读升级存储检查需要可信当前部署和同一互斥授权。')
        return self._observe(context,permit=permit)

    def inspect_retained(self,execution,context):
        """Maintenance-only path; never converts retained roots to live state."""
        from .upgrade_recovery import UpgradeRecoveryExecution
        if (not isinstance(execution,UpgradeRecoveryExecution)
                or execution.requests.queue.coordinator is not self.coordinator
                or not isinstance(context,RetainedDeploymentComponents)
                or not _origin_matches(context)):
            raise ValueError('保留存储核对需要同一原任务的新恢复授权和可信物理来源。')
        execution.check()
        if context.version!=execution.original:raise ValueError('保留存储不是原恢复授权绑定的版本。')
        result=self._observe(context,permit=execution.permit)
        execution.check()
        return result

    def inspect_published_cleanup(self,execution,context):
        """Exact stopped-current roots under original publication cleanup authority."""
        from .published_upgrade_cleanup import PublishedCleanupExecution
        if (not isinstance(execution,PublishedCleanupExecution)
                or execution.requests.queue.coordinator is not self.coordinator
                or not isinstance(context,RetainedDeploymentComponents) or not _origin_matches(context)):
            raise ValueError('发布收尾存储需要原任务执行权和已核对物理来源。')
        if execution.check()!=context.version:
            raise ValueError('发布收尾存储不属于当前认证版本。')
        result=self._observe(context,permit=execution.permit)
        execution.check()
        return result

    def inspect_retained_compensation(self,execution,context):
        """Same physical roots under a distinct real compensation grant."""
        from .application_versions import ApplicationVersion
        from .upgrade_compensation_state import CompensationExecution
        if (not isinstance(execution,CompensationExecution)
                or execution.operations.queue.coordinator is not self.coordinator
                or not isinstance(context,RetainedDeploymentComponents) or not _origin_matches(context)):
            raise ValueError('补偿存储核对需要真实新授权及原部署来源。')
        plan=execution.check()
        if context.version!=ApplicationVersion(**plan['input']['original_version']):raise ValueError('补偿存储不是原未发布部署。')
        result=self._observe(context,permit=execution.permit)
        execution.check()
        return result

    def _observe(self,context,*,permit):
        permit.check(self.coordinator.store)
        version=context.version;origin=context.origin
        versions=ApplicationVersions(self.coordinator)
        history=versions.history(version.deployment_id)
        if (not history or history[0]['version']!=json.loads(origin.initial_version.document())
                or history[-1]['version']!=json.loads(version.document())
                or origin.target.get('deployment_id')!=version.deployment_id):
            raise ValueError('升级存储不属于认证当前部署和原来源。')
        roots=origin.target.get('roots',{})
        if set(roots)!={'database','media','temporary','control'}:
            raise ValueError('当前部署缺少原批准的存储身份。')
        approved={}
        for role,record in roots.items():
            if (not isinstance(record,dict) or set(record)!={'path','device','inode','mount_id'}
                    or not isinstance(record['path'],str)):
                raise ValueError('原物理存储合同无效。')
            approved[role]=record['path']
        current=StorageRegistry(version.deployment_id,approved)
        before={}
        for role,path in current.roots.items():
            _trusted_root(path)
            sample=current.preflight(current.discover(role),required_bytes=0)
            from .storage_reattachment_state import historical_identity_matches
            if roots[role].get('path')!=sample.path or not historical_identity_matches(self.coordinator,
                    owner_kind='restore',owner_id=version.restore_id or version.installation_id,
                    contract_hash=hashlib.sha256(json.dumps(origin.target,sort_keys=True,separators=(',',':')).encode()).hexdigest(),
                    role=role,target=origin.target.get('target_id',role),path=sample.path,deployment_id=version.deployment_id,
                    historical={key:roots[role][key] for key in ('device','inode','mount_id')},actual=_identity(sample)):
                raise ValueError('当前部署存储根或挂载已变化，未采用来源目录。')
            before[role]=_identity(sample)
        paths=context.paths
        ordinary=version.restore_id is None
        expected={'postgres':current.roots['database']/context.database.name,
            'media':current.roots['media']/'data','temporary':current.roots['temporary']/('data' if ordinary else 'runtime'),
            'service-control':current.roots['control']/('service-'+hashlib.sha256(version.deployment_id.encode()).hexdigest()[:24] if ordinary else 'service')}
        if (any(Path(paths.get(role,''))!=path for role,path in expected.items())
                or Path(context.database.directory).parent!=current.roots['database']
                or Path(context.database.directory)!=expected['postgres']
                or Path(context.service.media_root)!=expected['media']
                or Path(context.service.temporary_root)!=expected['temporary']
                or Path(context.service.root)!=expected['service-control']):
            raise ValueError('当前PG、附件、临时或控制目录不是原物理部署。')
        for path in paths.values():_checked_directory(Path(path))
        target=self._policy['backup_target']
        if self.coordinator.storage.roots.get(target)!=self._backup_root:
            raise ValueError('原批准备份目标路径已变化。')
        result=StorageRegistry(version.deployment_id,{'database':current.roots['database'],
            'temporary':current.roots['temporary'],'backup':self._backup_root,
            'control':self.coordinator.store.root,'ledger':self.coordinator.capacity.root})
        _trusted_root(self._backup_root)
        sample=result.preflight(result.discover('backup'),required_bytes=0)
        from .storage_reattachment_state import historical_identity_matches
        if not historical_identity_matches(self.coordinator,owner_kind='policy',owner_id=version.deployment_id,
                contract_hash=hashlib.sha256(json.dumps(self._policy,sort_keys=True,separators=(',',':')).encode()).hexdigest(),
                role='backup',target=target,path=str(self._backup_root),deployment_id=version.deployment_id,
                historical=self._policy['backup_identity'],actual=_identity(sample)):
            raise ValueError('备份磁盘或挂载与私有批准身份不同。')
        backup_observed=_identity(sample)
        # A separate mount is optional. An alias of active data/control is not.
        # Shared devices are pooled by CapacityLedger rather than double-counted.
        backup_identity=(sample.device,sample.inode)
        for path in (*current.roots.values(),*paths.values(),self.coordinator.store.root,self.coordinator.capacity.root):
            path=Path(path);info=path.stat()
            if (self._backup_root.is_relative_to(path) or path.is_relative_to(self._backup_root)
                    or backup_identity==(info.st_dev,info.st_ino)):
                raise ValueError('备份目标不能与当前业务或控制目录重叠或互为物理别名。')
        # Check again after all directory reads; this is still not admission.
        for role in current.roots:
            if _identity(current.discover(role))!=before[role]:
                raise ValueError('解析期间当前部署挂载已变化。')
        if _identity(result.discover('backup'))!=backup_observed:
            raise ValueError('解析期间批准备份挂载已变化。')
        permit.check(self.coordinator.store)
        if versions.head(version.deployment_id)!=history[-1]:
            raise ValueError('存储检查期间当前应用指针已变化。')
        return result
