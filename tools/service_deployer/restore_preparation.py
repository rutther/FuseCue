"""Authenticated private staging before target database/media/key activation."""
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import os
import stat
from pathlib import Path

from . import backup_archive
from .control_files import file_bytes
from .execution_resources import directory_identity
from .restore_contract import RestoreBinding
from .storage import _checked_directory


@dataclass(frozen=True)
class AuthenticatedRestore:
    binding: RestoreBinding
    stage: Path = field(repr=False)
    ciphertext: Path = field(repr=False)
    recovery: dict = field(repr=False)
    manifest: dict = field(repr=False)
    recovery_key: bytes = field(repr=False)


def authenticate_restore(sources, resources, hold):
    resources.current(); hold.check()
    source, target = resources.source, resources.target
    archive = sources.verify(source)
    max_bytes = sources.max_bytes
    recovery_key = sources.recovery_key(source)
    if not isinstance(recovery_key, bytes) or len(recovery_key) != 32:
        raise ValueError('恢复来源的归档密钥无效。')
    root = _checked_directory(Path(target['roots']['temporary']['path']))
    relative = 'authenticate-' + resources.request_id.replace('-', '')[:24]
    resources.intent('directory', 'authentication', {'root': 'temporary', 'relative': relative})
    stage = root / relative
    stage.mkdir(mode=0o700, exist_ok=False)
    backup_archive.sync_directory(root)
    resources.observe('authentication', directory_identity(stage))
    resources.current(); hold.check()
    fd = os.open(archive, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    ciphertext = stage / 'source.scb'
    digest, copied = hashlib.sha256(), 0
    with os.fdopen(fd, 'rb') as input:
        info = os.fstat(input.fileno())
        expected = source['archive_identity']
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or expected != {key: getattr(info, 'st_' + key) for key in expected}):
            raise ValueError('来源归档在认证前已变化，未读取替代文件或管道。')
        with ciphertext.open('xb') as output:
            ciphertext.chmod(0o600)
            for chunk in iter(lambda: input.read(backup_archive.CHUNK), b''):
                copied += len(chunk)
                if copied > max_bytes + backup_archive.HEADER_LIMIT + 64:
                    raise ValueError('原密文复制超过批准限额。')
                digest.update(chunk); output.write(chunk)
            output.flush(); os.fsync(output.fileno())
        after = os.fstat(input.fileno())
        if expected != {key: getattr(after, 'st_' + key) for key in expected}:
            raise ValueError('原密文在读取期间发生变化。')
    ciphertext.chmod(0o400)
    backup_archive.sync_directory(stage)
    manifest = backup_archive.unseal(ciphertext, recovery_key, stage / 'archive', max_bytes=max_bytes)
    metadata = manifest['metadata']
    expected = {'backup_id': source['service_backup_id'], 'instance_id': source['business_instance_id'],
                'installation_id': source['origin_installation_id'], 'release_digest': source['release_digest']}
    if (not isinstance(metadata, dict) or set(metadata) != {*expected, 'volume'}
            or any(metadata.get(key) != value for key, value in expected.items())
            or not isinstance(metadata['volume'], dict)
            or set(metadata['volume']) != {'root_path','device','inode','references'}
            or not isinstance(metadata['volume']['references'], list)
            or len(metadata['volume']['references']) > 100000):
        raise ValueError('已认证归档的原业务、安装、备份、发行或附件关联不匹配。')
    if not {'database.dump', 'recovery.json'} <= {row['name'] for row in manifest['members']}:
        raise ValueError('已认证归档缺少原数据库或恢复密钥材料。')
    recovery = json.loads(file_bytes(stage / 'archive/recovery.json', private=True, limit=512 * 1024),
                          object_pairs_hook=backup_archive._unique)
    if (not isinstance(recovery, dict) or set(recovery) != {'schema_version','instance_id','secret_key','oidc_key','health_token','deployment_keys'}
            or type(recovery['schema_version']) is not int or recovery['schema_version'] != 1
            or recovery['instance_id'] != source['business_instance_id']
            or any(not isinstance(recovery[key], str) or not 32 <= len(recovery[key]) <= 512
                   for key in ('secret_key', 'health_token'))
            or not isinstance(recovery['oidc_key'], str) or len(recovery['oidc_key']) > 16384
            or not isinstance(recovery['deployment_keys'], dict)):
        raise ValueError('原业务的私有恢复材料不完整。')
    try:
        from cryptography.hazmat.primitives.serialization import load_pem_private_key
        from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
        key = load_pem_private_key(recovery['oidc_key'].encode(), password=None)
        if not isinstance(key, RSAPrivateKey) or key.key_size < 2048:
            raise ValueError()
    except (ValueError, TypeError):
        raise ValueError('原业务OIDC私钥无法核验，未生成替代密钥。') from None
    sources.verify(source)
    if not hmac.compare_digest(sources.recovery_key(source), recovery_key):
        raise ValueError('认证期间归档的原恢复密钥变化，未采用替代密钥。')
    resources.current(); hold.check()
    binding = RestoreBinding(**{key: source[key] for key in ('business_instance_id','origin_installation_id',
        'source_backup_id','source_deployment_id','release_digest')}, restore_request_id=resources.request_id,
        deployment_id=target['deployment_id'], archive_sha256=digest.hexdigest())
    prepared=AuthenticatedRestore(binding, stage, ciphertext, recovery, manifest, recovery_key)
    from .restore_manifest import record_manifest
    record_manifest(resources,prepared)
    return prepared
