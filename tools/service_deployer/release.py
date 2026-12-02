"""Service source-release verification independent of the website/plugin host.

The configured publisher key is supplied by deployment administration, never by
the release. This is an immutable source-tree contract, not an archive installer
or a Python sandbox. Dependencies are provisioned separately and must be pinned.
"""
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re

from .storage import _checked_directory, StorageError
from .signatures import verify_ed25519

DOMAIN = b'SiteOS.Service.Release.v1\0'
INSTALL_FENCE_CAPABILITY='pg-install-fence-v1'
INSTALL_RECEIPT_CAPABILITY='pg-install-receipt-v1'
PG_BACKUP_CLIENT_CAPABILITY='pg-backup-client-v1'
RESTORE_LOCAL_ACTIVATION_CAPABILITY='restore-local-activation-v1'
COMPATIBLE_UPGRADE_CAPABILITY='service-compatible-upgrade-v1'
NATIVE_STATE_INSPECTION_CAPABILITY='service-native-state-inspection-v1'
CHANNEL_SWITCH_MAINTENANCE_CAPABILITY='service-channel-switch-maintenance-v1'
SCHEMA_EVOLUTION_CAPABILITY='service-schema-evolution-v1'
ONLINE_COPY_CAPABILITY='service-online-copy-v1'
SUPPORTED_CAPABILITIES=((INSTALL_FENCE_CAPABILITY,),(INSTALL_FENCE_CAPABILITY,INSTALL_RECEIPT_CAPABILITY),
    (INSTALL_FENCE_CAPABILITY,INSTALL_RECEIPT_CAPABILITY,PG_BACKUP_CLIENT_CAPABILITY),
    (INSTALL_FENCE_CAPABILITY,INSTALL_RECEIPT_CAPABILITY,PG_BACKUP_CLIENT_CAPABILITY,RESTORE_LOCAL_ACTIVATION_CAPABILITY),
    (INSTALL_FENCE_CAPABILITY,INSTALL_RECEIPT_CAPABILITY,PG_BACKUP_CLIENT_CAPABILITY,
        RESTORE_LOCAL_ACTIVATION_CAPABILITY,COMPATIBLE_UPGRADE_CAPABILITY),
    (INSTALL_FENCE_CAPABILITY,INSTALL_RECEIPT_CAPABILITY,PG_BACKUP_CLIENT_CAPABILITY,
        RESTORE_LOCAL_ACTIVATION_CAPABILITY,COMPATIBLE_UPGRADE_CAPABILITY,NATIVE_STATE_INSPECTION_CAPABILITY),
    (INSTALL_FENCE_CAPABILITY,INSTALL_RECEIPT_CAPABILITY,PG_BACKUP_CLIENT_CAPABILITY,
        RESTORE_LOCAL_ACTIVATION_CAPABILITY,COMPATIBLE_UPGRADE_CAPABILITY,NATIVE_STATE_INSPECTION_CAPABILITY,
        CHANNEL_SWITCH_MAINTENANCE_CAPABILITY))
SUPPORTED_CAPABILITIES+=((*SUPPORTED_CAPABILITIES[-1],SCHEMA_EVOLUTION_CAPABILITY),)
SUPPORTED_CAPABILITIES+=((*SUPPORTED_CAPABILITIES[-1],ONLINE_COPY_CAPABILITY),)


class ReleaseError(ValueError):
    pass


@dataclass(frozen=True)
class ServiceRelease:
    root: Path
    version: str
    digest: str
    required_bytes: int
    document: bytes
    signature: bytes
    publisher_key: bytes
    verifier: object = field(default=verify_ed25519, repr=False, compare=False)
    capabilities: tuple = ()

    def revalidate(self):
        return verify_release(self.root, self.document, self.signature, self.publisher_key, verifier=self.verifier)


def _inventory(root):
    try:
        _checked_directory(root)
        files, size = {}, 0
        for path in sorted(root.rglob('*')):
            if path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction()):
                raise ReleaseError('发行目录不能包含链接。')
            parts = path.relative_to(root).parts
            if any(not re.fullmatch('[A-Za-z0-9_-][A-Za-z0-9_.-]*', part) or part.endswith('.')
                   or part.split('.')[0].upper() in {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)), *(f'LPT{i}' for i in range(1, 10))}
                   for part in parts):
                raise ReleaseError('发行目录名称无效。')
            if path.is_dir():
                continue
            dependency_contract=path.relative_to(root).as_posix()=='requirements-source.txt'
            if not path.is_file() or (path.suffix not in {'.py', '.html', '.css', '.js'} and not dependency_contract) or path.stat().st_nlink != 1:
                raise ReleaseError('发行目录包含未允许的文件。')
            body = path.read_bytes()
            size += len(body)
            if len(files) >= 1024 or size > 32 * 1024 * 1024 or len(body) > 4 * 1024 * 1024:
                raise ReleaseError('发行目录超出限额。')
            files[path.relative_to(root).as_posix()] = hashlib.sha256(body).hexdigest()
        if 'manage.py' not in files:
            raise ReleaseError('发行目录缺少服务启动入口。')
        return files, size
    except (OSError, StorageError) as error:
        raise ReleaseError('发行目录无法验证。') from error


def _encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')


def release_document(root, *, version, required_bytes, capabilities=None):
    if not isinstance(version, str) or not re.fullmatch(r'\d+\.\d+\.\d+', version):
        raise ReleaseError('服务版本无效。')
    files, size = _inventory(Path(root))
    if type(required_bytes) is not int or not size <= required_bytes <= 1024**5:
        raise ReleaseError('安装容量估算无效。')
    value={'schema_version':1,'id':'siteos.conversations-service','version':version,
           'required_bytes':required_bytes,'files':files}
    if capabilities is not None:
        if (not isinstance(capabilities,(list,tuple)) or tuple(capabilities) not in SUPPORTED_CAPABILITIES
                or not {'identity/management/commands/install_step.py','tools/service_deployer/installation_fence.py'}<=set(files)):
            raise ReleaseError('发行能力声明未知、不完整或缺少所需执行文件。')
        if INSTALL_RECEIPT_CAPABILITY in capabilities and not {
                'identity/install_review.py','identity/management/commands/provision_database.py',
                'tools/service_deployer/postgres.py'}<=set(files):
            raise ReleaseError('数据库恢复回执能力缺少所需核对命令。')
        if PG_BACKUP_CLIENT_CAPABILITY in capabilities and not {
                'tools/service_deployer/pg_client.py','service/backup.py',
                'identity/management/commands/service_backup.py','tools/service_deployer/backup_archive.py',
                'tools/service_deployer/backup_state.py','identity/migrations/0004_mediavolume_maintenance_id.py'} <= set(files):
            raise ReleaseError('备份客户端能力缺少所需命令或迁移。')
        if COMPATIBLE_UPGRADE_CAPABILITY in capabilities and not {
                'identity/management/commands/service_upgrade.py',
                'tools/service_deployer/upgrade_contract.py',
                'tools/service_deployer/release_transition.py'}<=set(files):
            raise ReleaseError('兼容版本切换能力缺少固定命令或原子PG回执实现。')
        if NATIVE_STATE_INSPECTION_CAPABILITY in capabilities and 'tools/service_deployer/transition_state.py' not in files:
            raise ReleaseError('原生状态核对能力缺少明确的转换状态协议实现。')
        if CHANNEL_SWITCH_MAINTENANCE_CAPABILITY in capabilities and not {
                'identity/management/commands/service_business.py',
                'tools/service_deployer/business_maintenance.py','tools/service_deployer/business_admission.py',
                'service/business_admission.py','siteos_conversations/admission.py'}<=set(files):
            raise ReleaseError('原渠道开关维护能力缺少固定命令和PG凭据实现。')
        if SCHEMA_EVOLUTION_CAPABILITY in capabilities and not {
                'service/migration_plans.py','identity/migration_transition.py',
                'tools/service_deployer/migration_plan.py'}<=set(files):
            raise ReleaseError('结构演进能力缺少签名迁移计划与固定执行器。')
        if ONLINE_COPY_CAPABILITY in capabilities and not {
                'identity/management/commands/service_online_copy.py','tools/service_deployer/online_copy.py',
                'tools/service_deployer/online_copy_contract.py','tools/service_deployer/online_copy_protocol.py'}<=set(files):
            raise ReleaseError('在线复制能力缺少固定单批命令和原检查点协议。')
        value.update(schema_version=2,capabilities=list(capabilities))
    return _encode(value)


def verify_release(root, document, signature, publisher_key, *, verifier=verify_ed25519):
    if not isinstance(document, bytes) or len(document) > 256 * 1024:
        raise ReleaseError('发行清单无效。')
    try:
        verifier(DOMAIN + document, signature, publisher_key)
        data = json.loads(document)
        if (not isinstance(data, dict) or type(data.get('schema_version')) is not int or data['schema_version'] not in (1,2)
                or set(data)!=({'schema_version','id','version','required_bytes','files'}|
                              ({'capabilities'} if data['schema_version']==2 else set()))
                or data['id'] != 'siteos.conversations-service' or _encode(data) != document):
            raise ValueError('Invalid manifest')
        current = release_document(root, version=data['version'], required_bytes=data['required_bytes'],
                                   capabilities=data['capabilities'] if data['schema_version']==2 else None)
        if current != document:
            raise ReleaseError('发行目录与签名内容不一致。')
        return ServiceRelease(Path(root), data['version'], hashlib.sha256(document).hexdigest(),
                              data['required_bytes'], document, signature, publisher_key, verifier,
                              tuple(data.get('capabilities',())))
    except (ValueError, TypeError, KeyError, UnicodeError):
        raise ReleaseError('发行物签名或完整性检查失败。') from None
