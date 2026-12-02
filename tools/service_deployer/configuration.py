"""Private deployment configuration and publisher-pinned source catalogs."""
from dataclasses import dataclass
import json
from pathlib import Path
import re
from .agent import DeploymentAgent
from .factory import coordinator_for
from .release import verify_release
from .state import InstallStore
from .storage import StorageRegistry
from .control_files import file_bytes
from .network_policy import validate_policy


def document(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Duplicate configuration field')
            result[key] = value
        return result
    result = json.loads(file_bytes(path, private=True, limit=65536), object_pairs_hook=unique)
    if not isinstance(result, dict) or type(result.get('schema_version')) is not int or result['schema_version'] != 1:
        raise ValueError('部署配置版本无效。')
    return result


@dataclass(frozen=True)
class AgentConfiguration:
    agent: object
    socket_path: Path
    allowed_uids: set
    socket_gid: int


def approved_runtime_catalog(value, releases):
    """Private approved files only; the source anchor also signs its runtime.

    Loading never imports an image or creates/stops an application. A catalog
    alone is insufficient to advertise executable upgrades.
    """
    from .runtime_release import verify_runtime
    from .upgrade_catalog import ApprovedServiceRuntimes
    if (not isinstance(value, dict) or set(value) != {'runtimes'}
            or not isinstance(value['runtimes'], list) or not 1 <= len(value['runtimes']) <= 32):
        raise ValueError('升级目录需要明确的已批准运行发行物。')
    runtimes = {}
    for row in value['runtimes']:
        if (not isinstance(row, dict) or set(row) != {'source_digest','archive','document','signature'}
                or not isinstance(row['source_digest'],str) or row['source_digest'] not in releases
                or row['source_digest'] in runtimes
                or any(not isinstance(row[key],str) or not Path(row[key]).is_absolute()
                       for key in ('archive','document','signature'))):
            raise ValueError('升级运行目录字段、源身份或路径无效。')
        release = releases[row['source_digest']]
        runtime = verify_runtime(Path(row['archive']), file_bytes(row['document'], trusted=True, limit=8192),
            file_bytes(row['signature'], trusted=True, limit=64), release.publisher_key, verifier=release.verifier)
        if runtime.source_digest != release.digest:
            raise ValueError('批准运行发行物不属于指定的原签名源。')
        runtimes[release.digest] = runtime
    return ApprovedServiceRuntimes(releases, runtimes)


def load_agent(path):
    value = document(path)
    fields = {'schema_version', 'instance_id', 'state_root', 'roots', 'vault_key_file', 'socket_path',
              'allowed_uids', 'socket_gid', 'releases', 'database_targets'}
    if fields - set(value) or set(value) - fields - {'capacity', 'backup', 'restore_targets', 'restore', 'application_upgrades', 'upgrade_backup', 'restore_source', 'upgrade_execution'}:
        raise ValueError('部署代理配置字段无效。')
    if (not isinstance(value['roots'], dict) or not 1 <= len(value['roots']) <= 32
            or not isinstance(value['releases'], list) or not 1 <= len(value['releases']) <= 32
            or not isinstance(value['database_targets'], dict) or not 1 <= len(value['database_targets']) <= 32
            or not isinstance(value['allowed_uids'], list) or not value['allowed_uids']
            or any(type(uid) is not int or not 0 <= uid < 2**31 for uid in value['allowed_uids'])
            or type(value['socket_gid']) is not int or not 0 <= value['socket_gid'] < 2**31
            or not Path(value['socket_path']).is_absolute()):
        raise ValueError('部署代理目标配置无效。')
    storage = StorageRegistry(value['instance_id'], value['roots'])
    releases = {}
    for row in value['releases']:
        if not isinstance(row, dict) or set(row) != {'root', 'document', 'signature', 'publisher_key'}:
            raise ValueError('发行目录配置无效。')
        release = verify_release(Path(row['root']), file_bytes(row['document']), file_bytes(row['signature'], limit=64),
                                 file_bytes(row['publisher_key'], trusted=True, limit=32))
        if release.digest in releases:
            raise ValueError('不能重复登记发行版本。')
        releases[release.digest] = release
    upgrades = approved_runtime_catalog(value['application_upgrades'], releases) if 'application_upgrades' in value else None
    if 'upgrade_execution' in value:
        from .upgrade_catalog import BoundedMaintenanceRuntimes
        upgrades=BoundedMaintenanceRuntimes(upgrades,value['upgrade_execution'])
    for key, row in value['database_targets'].items():
        if not re.fullmatch('[A-Za-z0-9_-]{1,80}', key) or not isinstance(row, dict) or not isinstance(row.get('label'), str):
            raise ValueError('数据库目标标识无效。')
        kind = row.get('kind', 'external')
        fields = {'label', 'kind'}
        if kind == 'managed':
            fields |= {'postgres_image', 'service_image', 'postgres_uid', 'postgres_gid', 'service_environment'}
            if (any(not re.fullmatch('sha256:[a-f0-9]{64}', row.get(name, '')) for name in ('postgres_image', 'service_image'))
                    or any(type(row.get(name)) is not int or row[name] <= 0 for name in ('postgres_uid', 'postgres_gid'))):
                raise ValueError('受管容器需要固定镜像和非root数据库身份。')
            optional = {'python', 'extra_labels', 'image_contract', 'network_policy'}
            if 'network_policy' in row:
                row['network_policy']=validate_policy(row['network_policy'])
        elif kind == 'provisioned':
            fields |= {'admin', 'service'}
            optional = set()
        elif kind == 'external':
            fields |= {'runtime', 'migration'}
            optional = set()
            # Historical external records can omit the explicit kind.
            if 'kind' not in row:
                fields.remove('kind')
        else:
            raise ValueError('数据库部署方式无效。')
        if fields - set(row) or set(row) - fields - optional:
            raise ValueError('数据库部署配置包含未知或缺失字段。')
    key = file_bytes(value['vault_key_file'], private=True, limit=512).strip()
    store = InstallStore(Path(value['state_root']))
    coordinator = coordinator_for(store, storage, releases, key, value['database_targets'],capacity=value.get('capacity'))
    backup = None
    if 'backup' in value:
        from .managed_backup import ManagedBackupAdapter
        backup = ManagedBackupAdapter(coordinator, value['database_targets'], value['backup'], catalog=upgrades)
    upgrade_backup = None
    if 'upgrade_backup' in value:
        if backup is None or coordinator.capacity is None or upgrades is None:
            raise ValueError('当前升级备份需要批准运行目录、原私有备份密钥和共享容量。')
        from .upgrade_storage import UpgradeBackupStorage
        from .upgrade_capacity import UpgradeCapacity
        from .upgrade_backup import UpgradeBackupProducer
        selected=UpgradeBackupStorage(coordinator,value['upgrade_backup'])
        if selected.budget['max_backup_bytes']>backup.policy['max_bytes']:
            raise ValueError('当前升级备份不能超过原批准归档上限。')
        upgrade_backup=UpgradeBackupProducer(UpgradeCapacity(coordinator,selected.budget),
            backup.policy['key_file'],storage=selected)
    restore_targets = None
    if 'restore_targets' in value:
        from .restore_targets import RestoreTargets
        restore_targets = RestoreTargets(value['restore_targets'], source_instance=value['instance_id'])
        if any(row['database_connection'] not in value['database_targets']
               or value['database_targets'][row['database_connection']].get('kind') != 'managed'
               for row in restore_targets.rows.values()):
            raise ValueError('恢复目标必须绑定私有批准的受管数据库配置。')
    restore_adapter = None
    if 'restore' in value:
        if (backup is None and 'restore_source' not in value) or coordinator.capacity is None or restore_targets is None or not restore_targets.rows:
            raise ValueError('受管恢复需要明确来源、共享容量和批准目标。')
        from .backup_requests import BackupRequests
        from .restore_sources import RestoreSources
        from .managed_restore import ManagedRestoreAdapter
        sources=(_restore_source(coordinator,value['restore_source']) if 'restore_source' in value
            else RestoreSources(BackupRequests(coordinator, backup)))
        restore_adapter = ManagedRestoreAdapter(coordinator, sources,
            restore_targets, value['database_targets'], value['restore'])
    elif 'restore_source' in value:
        raise ValueError('独立备份来源必须同时配置恢复执行策略。')
    if 'upgrade_execution' in value and upgrade_backup is None:
        raise ValueError('V1维护升级需要可执行备份及共享容量。')
    agent=DeploymentAgent(coordinator, value['database_targets'], backup_adapter=backup,
        restore_targets=restore_targets, restore_adapter=restore_adapter, upgrade_catalog=upgrades,
        upgrade_backup_preparer=upgrade_backup)
    if 'upgrade_execution' in value:
        queue=agent.application_upgrades
        if (queue is None or agent._upgrade_candidate_backend is None
                or queue.recoveries.inspector is None or queue.recoveries.continuation is None
                or queue.published_cleanup.driver is None or agent._upgrade_workflow is None):
            raise ValueError('V1维护升级缺少原任务恢复或收尾执行链。')
        queue.backend=agent._upgrade_candidate_backend
        agent._upgrade_adapter=queue.backend
    return AgentConfiguration(agent, Path(value['socket_path']),
                              set(value['allowed_uids']), value['socket_gid'])


def _restore_source(coordinator,value):
    """Read a private approved source descriptor, never load its live agent.

    Only read-side control authentication is constructed. Source sockets,
    workers, backup/restore adapters and large runtime archives are not loaded.
    A missing source control is rejected rather than initialized as a new one.
    """
    from .coordinator import InstallCoordinator
    from .control_readonly import ReadOnlyControlStore
    from .upgrade_restore_sources import UpgradeRestoreSources
    if (not isinstance(value,dict) or set(value)!={'kind','config','deployment_id','max_bytes'}
            or value['kind']!='published_upgrade_backup_v1' or not isinstance(value['config'],str)
            or not Path(value['config']).is_absolute()):
        raise ValueError('恢复来源必须引用私有批准的发布部署配置。')
    source=document(value['config'])
    if source.get('restore_source') is not None:
        raise ValueError('恢复来源不能递归引用另一个来源。')
    root=Path(source['state_root'])
    _checked=root/'install.sqlite3'
    if not _checked.is_file() or _checked.is_symlink():
        raise ValueError('原来源控制记录不存在，不会创建替代安装。')
    if root.resolve()==coordinator.store.root.resolve():
        raise ValueError('当前来源恢复需要独立目标控制日志。')
    def forbidden(*args):raise ValueError('来源控制器只允许核对，不执行部署。')
    existing=InstallCoordinator(ReadOnlyControlStore(root),StorageRegistry(source['instance_id'],source['roots']),{},
        file_bytes(source['vault_key_file'],private=True,limit=512).strip(),forbidden)
    return UpgradeRestoreSources(coordinator,existing,value['deployment_id'],max_bytes=value['max_bytes'])
