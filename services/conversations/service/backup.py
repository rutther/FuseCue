"""Offline/deployment-admin backup operations; never exposed as Web commands.

Business DB + immutable private media share one exported PG snapshot. A durable
media freeze prevents new writers; an unknown writer requires reconciliation.
Encrypted archives require a separate recovery key, never stored in the archive.
"""
from contextlib import ExitStack
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import uuid
import selectors
import time

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Sum
from identity.models import MediaVolume, MediaUpload, MediaQuota, ServiceInstallation
from siteos_conversations.models import Attachment, ChannelAccount, Message, DeliveryAttempt
from tools.service_deployer import backup_archive
from . import media


class BackupError(ValueError):
    pass


def freeze_media(operation):
    operation = uuid.UUID(str(operation))
    with transaction.atomic():
        root, info = media._root_identity()
        if not MediaVolume.objects.filter(pk=1).exists():
            media._locked_volume(initialize=True)
        volume = MediaVolume.objects.select_for_update().get(pk=1)
        media._match(volume, root, info)
        if volume.maintenance_id not in (None, operation) or MediaUpload.objects.filter(state='writing').exists():
            raise BackupError('已有维护或未知附件写入，需要先核对，未自动取消任务。')
        volume.maintenance_id = operation
        volume.save(update_fields=['maintenance_id'])


def unfreeze_media(operation):
    with transaction.atomic():
        volume = MediaVolume.objects.select_for_update().get(pk=1)
        media._match(volume, *media._root_identity())
        if volume.maintenance_id != uuid.UUID(str(operation)) or MediaUpload.objects.filter(state='writing').exists():
            raise BackupError('不能解除其他任务或未知写入的冻结。')
        volume.maintenance_id = None
        volume.save(update_fields=['maintenance_id'])


class PgTools:
    """Trusted local CLI prefixes selected by deployment admin, never HTTP input.

Managed deployments may supply pinned pg-client loader prefixes. The business
Web gets no Docker socket; passwords only enter child environment, never argv.
"""
    def __init__(self, dump=('pg_dump',), restore=('pg_restore',)):
        self.dump_prefix, self.restore_prefix = tuple(dump), tuple(restore)

    def _environment(self):
        config = connection.settings_dict
        environment = {k: v for k, v in os.environ.items() if not k.startswith('PG')}
        environment.update(PGDATABASE=config['NAME'], PGUSER=config['USER'], PGPASSWORD=config['PASSWORD'],
                           PGHOST=config['HOST'], PGPORT=str(config['PORT']))
        for name in ('sslmode', 'sslrootcert', 'sslcert', 'sslkey'):
            if name in config.get('OPTIONS', {}):
                environment['PG' + name.upper()] = config['OPTIONS'][name]
        return environment

    def _run(self, command, *, input=None, output=None):
        with tempfile.TemporaryFile() as diagnostic:
            try:
                result = subprocess.run(command, stdin=input, stdout=output, stderr=diagnostic,
                                        env=self._environment(), timeout=600, check=False)
            except (OSError, subprocess.TimeoutExpired):
                raise BackupError('PostgreSQL备份工具不可用或超时；原任务保留供核对。') from None
            if result.returncode or diagnostic.tell():
                raise BackupError('PostgreSQL备份工具未无警告完成；未输出秘密诊断。')

    def dump(self, snapshot, target, *, max_bytes):
        if not re.fullmatch('[A-Fa-f0-9-]{1,80}', snapshot):
            raise BackupError('PostgreSQL快照标识无效。')
        with Path(target).open('xb') as output:
            Path(target).chmod(0o600)
            command = [*self.dump_prefix, '--no-password', '--format=custom', '--no-owner', '--no-acl',
                       '--snapshot=' + snapshot]
            if os.name != 'posix':
                raise BackupError('受控流式数据库导出需要POSIX管道。')
            with tempfile.TemporaryFile() as diagnostic:
                process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=diagnostic, env=self._environment())
                total, deadline = 0, time.monotonic() + 600
                try:
                    with selectors.DefaultSelector() as selector:
                        selector.register(process.stdout, selectors.EVENT_READ)
                        while True:
                            if time.monotonic() > deadline:
                                raise BackupError('数据库导出超时。')
                            if not selector.select(timeout=1):
                                continue
                            chunk = process.stdout.read1(backup_archive.CHUNK)
                            if not chunk:
                                break
                            total += len(chunk)
                            if total > max_bytes:
                                raise BackupError('数据库导出超过批准的备份容量。')
                            output.write(chunk)
                    if process.wait(timeout=10) or diagnostic.tell():
                        raise BackupError('数据库导出未无警告完成。')
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=10)
                    process.stdout.close()
            output.flush(); os.fsync(output.fileno())

    def restore(self, source):
        with Path(source).open('rb') as input:
            self._run([*self.restore_prefix, '--no-password', '--no-owner', '--no-acl', '--exit-on-error',
                       '--single-transaction', '--dbname=' + connection.settings_dict['NAME']], input=input,
                      output=subprocess.DEVNULL)


def _installation():
    row = ServiceInstallation.objects.get(pk=1)
    if row.instance_id != settings.CONVERSATIONS_INSTANCE_ID or row.release_digest != settings.CONVERSATIONS_RELEASE_DIGEST:
        raise BackupError('服务安装身份与部署配置不一致。')
    return row


def _operation_root(journal, root, max_bytes):
    root = Path(root)
    if (not root.is_absolute() or root.resolve(strict=True) != root
            or root != journal.store.root.parent or type(max_bytes) is not int or max_bytes < 1
            or (os.name == 'posix' and (root.stat().st_uid != os.geteuid() or root.stat().st_mode & 0o077))):
        raise BackupError('备份目录、控制记录或容量配置不匹配。')
    # Includes dump, encrypted output, authenticated readback and extraction.
    # A conservative bound; cross-instance shared peak reservations remain a
    # separate deployment-level admission requirement, not a filesystem quota.
    if shutil.disk_usage(root).free < max_bytes * 4 + 64 * 1024**2:
        raise BackupError('备份或恢复临时峰值空间不足。')
    return root


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _archive_fingerprint(source, limit):
    path = Path(source)
    info = path.lstat()
    if path.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
        raise BackupError('备份源不是批准体积内的独占普通文件。')
    with path.open('rb') as stream:
        return backup_archive._digest(stream, limit)[1]


def _members(operation, stack):
    volume = MediaVolume.objects.get(pk=1)
    if volume.maintenance_id != uuid.UUID(operation):
        raise BackupError('原备份冻结已改变。')
    refs = list(Attachment.objects.exclude(storage_ref='').order_by('id').values('id', 'storage_ref', 'status', 'size_bytes', 'sha256'))
    uploads = {row.pk.hex: row for row in MediaUpload.objects.select_related('attachment')}
    members = {}
    root_fd = stack.enter_context(media._root_fd())
    for name in os.listdir(root_fd):
        if not re.fullmatch(r'[a-f0-9]{32}\.(blob|part)', name) or name[:32] not in uploads:
            raise BackupError('附件目录有未核对的文件，不会忽略或清理。')
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
        stream = stack.enter_context(os.fdopen(fd, 'rb'))
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > uploads[name[:32]].attachment.size_bytes:
            raise BackupError('附件文件不符合原任务边界。')
        members['media/' + name] = stream
    for row in refs:
        name = 'media/' + row['storage_ref']
        if name not in members:
            raise BackupError('数据库引用的附件缺失。')
        if uploads[row['storage_ref'][:32]].attachment_id != row['id']:
            raise BackupError('附件引用与原上传任务不一致。')
        stream = members[name]
        size, digest = backup_archive._digest(stream, row['size_bytes'])
        stream.seek(0)
        if row['status'] == 'ready' and (size != row['size_bytes'] or digest != row['sha256']):
            raise BackupError('数据库引用的附件大小或摘要不一致。')
    return members, {'root_path': volume.root_path, 'device': volume.device, 'inode': volume.inode,
                     'references': refs}


def _verify_usage():
    reserved_total = reserved_files = 0
    for quota in MediaQuota.objects.all():
        rows = MediaUpload.objects.filter(workspace_id=quota.workspace_id)
        used = rows.filter(state='ready').aggregate(n=Sum('attachment__size_bytes'))['n'] or 0
        pending = rows.exclude(state='ready')
        reserved = pending.aggregate(n=Sum('attachment__size_bytes'))['n'] or 0
        if (quota.used_bytes, quota.reserved_bytes) != (used, reserved):
            raise BackupError('工作区附件用量与持久任务不一致。')
        reserved_total += reserved
        reserved_files += pending.count()
    volume = MediaVolume.objects.get(pk=1)
    if (volume.reserved_bytes, volume.reserved_files) != (reserved_total, reserved_files):
        raise BackupError('附件总预留与工作区用量不一致。')


def verify_reference_manifest(volume, manifest):
    members = {row['name']: row for row in manifest['members']}
    for reference in volume['references']:
        member = members.get('media/' + reference['storage_ref'])
        if member is None or (reference['status'] == 'ready' and
                (member['size'], member['sha256']) != (reference['size_bytes'], reference['sha256'])):
            raise BackupError('最终归档的附件与同快照数据库引用不一致。')


def create_backup(journal, key, output_root, request_key, *, tools=None, max_bytes=10 * 1024**3, extra_keys=None):
    if connection.vendor != 'postgresql' or connection.in_atomic_block:
        raise BackupError('完整备份需要独立的PostgreSQL事务边界。')
    output_root = _operation_root(journal, output_root, max_bytes)
    installation = _installation()
    request_digest = _fingerprint({'kind': 'backup', 'installation': str(installation.operation_id),
        'release': installation.release_digest, 'root': str(output_root), 'media': str(settings.MEDIA_ROOT),
        'key_fingerprint': hashlib.sha256(key).hexdigest(), 'extra_keys': extra_keys or {}, 'max_bytes': max_bytes})
    row = journal.create('backup', request_key, {'instance_id': installation.instance_id, 'request_digest': request_digest})
    if row['state'] == 'succeeded':
        return row
    token = journal.claim(row['id'])
    directory = Path(output_root) / row['id']
    directory.mkdir(mode=0o700, exist_ok=False)
    backup_archive.sync_directory(output_root)
    try:
        journal.phase(row['id'], token, 'freeze')
        freeze_media(row['id'])
        journal.phase(row['id'], token, 'snapshot')
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
                cursor.execute('SELECT pg_export_snapshot()')
                snapshot = cursor.fetchone()[0]
            with ExitStack() as stack:
                members, volume = _members(row['id'], stack)
                _verify_usage()
                journal.phase(row['id'], token, 'dump')
                (tools or PgTools()).dump(snapshot, directory / 'database.dump', max_bytes=max_bytes)
                members['database.dump'] = stack.enter_context((directory / 'database.dump').open('rb'))
                recovery = {'schema_version': 1, 'instance_id': installation.instance_id,
                    'secret_key': settings.SECRET_KEY, 'oidc_key': settings.OAUTH2_PROVIDER.get('OIDC_RSA_PRIVATE_KEY', ''),
                    'health_token': settings.CONVERSATIONS_HEALTH_TOKEN, 'deployment_keys': extra_keys or {}}
                members['recovery.json'] = io.BytesIO(json.dumps(recovery, sort_keys=True).encode())
                metadata = {'backup_id': row['id'], 'instance_id': installation.instance_id,
                    'installation_id': str(installation.operation_id), 'release_digest': installation.release_digest,
                    'volume': volume}
                journal.phase(row['id'], token, 'encrypt')
                sealed = backup_archive.seal(directory / 'backup.scb', key, metadata, members, max_bytes=max_bytes)
                verify_reference_manifest(volume, sealed)
        journal.phase(row['id'], token, 'verify')
        # Full authenticated readback precedes releasing source writes. The
        # temporary extraction is private and consists only of this operation.
        backup_archive.unseal(directory / 'backup.scb', key, directory / 'verified', max_bytes=max_bytes)
        shutil.rmtree(directory / 'verified')
        (directory / 'database.dump').unlink()
        backup_archive.sync_directory(directory)
        unfreeze_media(row['id'])
        journal.phase(row['id'], token, 'complete', state='succeeded')
        return journal.get(row['id'])
    except Exception:
        journal.phase(row['id'], token, 'inspect_required', state='needs_recovery')
        raise BackupError('备份未完成，原任务、文件及可能存在的冻结已保留供核对。') from None


def restore_backup(journal, key, source, output_root, request_key, *, tools=None, max_bytes=10 * 1024**3):
    if connection.vendor != 'postgresql' or connection.in_atomic_block:
        raise BackupError('恢复需要独立的PostgreSQL事务边界。')
    output_root = _operation_root(journal, output_root, max_bytes)
    request_digest = _fingerprint({'kind': 'restore', 'root': str(output_root), 'media': str(settings.MEDIA_ROOT),
        'key_fingerprint': hashlib.sha256(key).hexdigest(), 'max_bytes': max_bytes,
        'source': _archive_fingerprint(source, max_bytes + backup_archive.HEADER_LIMIT + 128),
        'release': settings.CONVERSATIONS_RELEASE_DIGEST})
    row = journal.create('restore', request_key, {'instance_id': settings.CONVERSATIONS_INSTANCE_ID, 'request_digest': request_digest})
    token = journal.claim(row['id'])
    directory = Path(output_root) / row['id']
    directory.mkdir(mode=0o700, exist_ok=False)
    backup_archive.sync_directory(output_root)
    try:
        journal.phase(row['id'], token, 'authenticate')
        manifest = backup_archive.unseal(source, key, directory / 'extracted', max_bytes=max_bytes)
        metadata = manifest['metadata']
        if (metadata['instance_id'] != settings.CONVERSATIONS_INSTANCE_ID
                or metadata['release_digest'] != settings.CONVERSATIONS_RELEASE_DIGEST):
            raise BackupError('恢复目标的实例或发行版本不兼容。')
        root, info = media._root_identity()
        if any(root.iterdir()):
            raise BackupError('恢复附件目标必须为空，不会覆盖旧文件。')
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname!='information_schema'")
            if cursor.fetchone()[0] != 0:
                raise BackupError('恢复数据库必须为空，不会清理已有表。')
        journal.phase(row['id'], token, 'restore_media')
        source_media = directory / 'extracted' / 'media'
        if source_media.exists():
            for path in source_media.iterdir():
                target = root / path.name
                with path.open('rb') as input, target.open('xb') as output:
                    target.chmod(0o600)
                    shutil.copyfileobj(input, output, length=backup_archive.CHUNK)
                    output.flush(); os.fsync(output.fileno())
                if path.suffix == '.blob':
                    target.chmod(0o400)
        backup_archive.sync_directory(root)
        journal.phase(row['id'], token, 'restore_database')
        (tools or PgTools()).restore(directory / 'extracted' / 'database.dump')
        journal.phase(row['id'], token, 'verify')
        with transaction.atomic():
            installation = _installation()
            volume = MediaVolume.objects.select_for_update().get(pk=1)
            original = metadata['volume']
            if (str(installation.operation_id) != metadata['installation_id']
                    or str(volume.maintenance_id) != metadata['backup_id']
                    or (volume.root_path, volume.device, volume.inode) !=
                       (original['root_path'], original['device'], original['inode'])):
                raise BackupError('数据库与附件原身份不匹配。')
            volume.root_path, volume.device, volume.inode = str(root), info.st_dev, str(info.st_ino)
            volume.maintenance_id = uuid.UUID(row['id'])
            volume.save()
            # Restore is deliberately fenced: it never starts a process or
            # resumes sends. Previous unknown deliveries must not be replayed.
            ChannelAccount.objects.update(send_enabled=False, receive_enabled=False)
            unknown = DeliveryAttempt.objects.filter(status='claimed').values_list('message_id', flat=True)
            Message.objects.filter(pk__in=unknown, state='sending').update(state='unknown')
            DeliveryAttempt.objects.filter(status='claimed').update(status='unknown', error_code='restore_review_required')
        with ExitStack() as stack:
            _, restored_volume = _members(row['id'], stack)
            if restored_volume['references'] != metadata['volume']['references']:
                raise BackupError('恢复后的附件引用清单不一致。')
            _verify_usage()
        journal.phase(row['id'], token, 'verified', state='awaiting_activation')
        return journal.get(row['id'])
    except Exception:
        journal.phase(row['id'], token, 'inspect_required', state='needs_recovery')
        raise BackupError('恢复未完成，目标数据与原任务已保留，未启动业务。') from None


def enable_local_writes(journal, operation, *, expected_epoch=None):
    """Deployment-admin review step. Channels stay paused, never resume sends."""
    token = journal.claim_activation(operation, expected_epoch=expected_epoch)
    try:
        _installation()
        recovery_path = journal.store.root.parent / operation / 'extracted' / 'recovery.json'
        recovery = json.loads(recovery_path.read_text())
        if (recovery['instance_id'] != settings.CONVERSATIONS_INSTANCE_ID
                or recovery['secret_key'] != settings.SECRET_KEY
                or recovery['oidc_key'] != settings.OAUTH2_PROVIDER.get('OIDC_RSA_PRIVATE_KEY', '')
                or recovery['health_token'] != settings.CONVERSATIONS_HEALTH_TOKEN):
            raise BackupError('尚未加载已恢复的服务密钥，不能启用写入。')
        if ChannelAccount.objects.exclude(send_enabled=False, receive_enabled=False).exists():
            raise BackupError('恢复目标的渠道收发尚未全部暂停，需要先核对。')
        unfreeze_media(operation)
        journal.phase(operation, token, 'complete', state='succeeded')
        return journal.get(operation)
    except Exception:
        journal.phase(operation, token, 'inspect_required', state='needs_recovery')
        raise BackupError('恢复启用未完成，渠道没有自动启用。') from None
