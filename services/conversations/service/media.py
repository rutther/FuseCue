"""Private local media with committed reservations and bounded streaming.

No platform HTTP here. Call from an authenticated endpoint or an explicitly
authorized channel worker. Failed/interrupted writes retain bytes AND reservation
until an explicit reconciliation; elapsed time never releases their capacity.
POSIX descriptor-relative IO is required for content access, rather than a weaker
path-only fallback. No filesystem operation occurs in a long write transaction.
"""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from identity.models import MediaQuota, MediaUpload, MediaVolume
from siteos_conversations import api
from siteos_conversations.models import Attachment, Message


class MediaStorageError(Exception):
    pass


class MediaCapacityError(MediaStorageError):
    pass


class MediaIntegrityError(MediaStorageError):
    pass


def _option(name, default, minimum=1):
    value = getattr(settings, name, default)
    if type(value) is not int or not minimum <= value <= 2**60:
        raise MediaStorageError('附件容量配置无效。')
    return value


def _root_identity():
    root = Path(settings.MEDIA_ROOT).absolute()
    try:
        if root.resolve(strict=True) != root:
            raise MediaStorageError('附件目录不能通过链接访问。')
        info = root.lstat()
        if (not stat.S_ISDIR(info.st_mode) or
                (os.name == 'posix' and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
            raise MediaStorageError('附件目录必须由服务身份私有持有。')
        if os.name == 'posix' and info.st_mode & 0o700 != 0o700:
            raise MediaStorageError('附件目录不可读写。')
        return root, info
    except OSError:
        raise MediaStorageError('附件存储不可用。') from None


def _match(volume, root, info):
    if (volume.root_path, volume.device, volume.inode) != (str(root), info.st_dev, str(info.st_ino)):
        raise MediaStorageError('附件挂载身份已改变，需要部署管理员核对。')


def _locked_volume(*, initialize=False):
    root, info = _root_identity()
    if initialize:
        if (not MediaVolume.objects.filter(pk=1).exists() and
                Attachment.objects.exclude(storage_ref='').exists()):
            raise MediaStorageError('已有附件引用需要先核对存储及用量，不能按零初始化。')
        MediaVolume.objects.get_or_create(pk=1, defaults={
            'root_path': str(root), 'device': info.st_dev, 'inode': str(info.st_ino)})
    try:
        volume = MediaVolume.objects.select_for_update().get(pk=1)
    except MediaVolume.DoesNotExist:
        raise MediaStorageError('附件存储尚未初始化。') from None
    _match(volume, root, info)
    if volume.maintenance_id is not None:
        raise MediaStorageError('附件正在备份或恢复核对中，写入已暂停。')
    return volume


@contextmanager
def _root_fd():
    if os.open not in os.supports_dir_fd:
        raise MediaStorageError('私有附件需要支持目录描述符的文件系统。')
    root, info = _root_identity()
    volume = MediaVolume.objects.get(pk=1)
    _match(volume, root, info)
    fd = None
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        _match(volume, root, os.fstat(fd))
        yield fd
        # A path replaced during IO never receives a published DB reference.
        current, current_info = _root_identity()
        _match(volume, current, current_info)
    except OSError:
        raise MediaStorageError('附件文件不可安全访问。') from None
    finally:
        if fd is not None:
            os.close(fd)


def _readable(context, attachment_id):
    threads = api.visible_conversations(context).filter(privacy_state='active')
    row = Attachment.objects.select_related('message__conversation').filter(
        pk=attachment_id, message__conversation__in=threads).first()
    if row is None or row.status != 'ready' or row.retired_at is not None:
        raise PermissionDenied('附件不在当前授权范围或尚未就绪。')
    return row


def reserve(context, message_id, *, key, filename, content_type, size_bytes, sha256):
    return _reserve(context, message_id, key=key, filename=filename, content_type=content_type,
                    size_bytes=size_bytes, sha256=sha256)


def _reserve(context, message_id, *, key, filename, content_type, size_bytes, sha256, received_attachment=None):
    """Reserve before reading any upload bytes. Same key never double-charges."""
    if (type(size_bytes) is not int or not 1 <= size_bytes <= _option('CONVERSATIONS_MEDIA_FILE_LIMIT', 25 * 1024**2)
            or not isinstance(sha256, str) or not re.fullmatch('[a-f0-9]{64}', sha256)
            or not isinstance(key, str) or not re.fullmatch('[A-Za-z0-9_.:-]{1,100}', key)
            or not isinstance(filename, str) or not 1 <= len(filename) <= 255
            or any(ord(c) < 32 or c in '/\\' for c in filename)
            or not isinstance(content_type, str) or not re.fullmatch('[a-zA-Z0-9!#$&^_.+-]+/[a-zA-Z0-9!#$&^_.+-]+', content_type)
            or len(content_type) > 120):
        raise ValidationError('附件名称、大小、摘要或类型无效。')
    fingerprint = api._digest({'message': message_id, 'filename': filename, 'content_type': content_type,
                               'size': size_bytes, 'sha256': sha256})
    with transaction.atomic():
        from .business_admission import require_available
        require_available()
        volume = _locked_volume(initialize=True)
        MediaQuota.objects.get_or_create(workspace_id=context.site.pk, defaults={
            'limit_bytes': _option('CONVERSATIONS_MEDIA_WORKSPACE_QUOTA', 1024**3)})
        quota = MediaQuota.objects.select_for_update().get(workspace_id=context.site.pk)
        message = Message.objects.filter(pk=message_id,
            conversation__account__inbox__site_id=context.site.pk).first()
        if message is None:
            raise PermissionDenied('无法访问此消息。')
        actor, thread = api._locked_thread(context, message.conversation_id, 'conversations.reply')
        previous = MediaUpload.objects.filter(workspace_id=context.site.pk, actor=actor, key=key).first()
        if previous:
            if previous.fingerprint != fingerprint:
                raise api.CommandConflict('附件操作标识对应了不同内容。')
            return previous
        # Public browser uploads cannot alter received or already-sent messages.
        if received_attachment is not None:
            attachment = Attachment.objects.select_for_update().filter(pk=received_attachment, message=message,
                status='pending', retired_at__isnull=True).first()
            if message.direction != 'inbound' or attachment is None or attachment.storage_ref:
                raise PermissionDenied('入站附件状态已改变。')
            if MediaUpload.objects.filter(attachment=attachment).exists():
                raise MediaIntegrityError('此附件已有下载任务，请核对原任务。')
        elif message.direction != 'internal' or message.author_id != actor.pk:
            raise PermissionDenied('只能给自己尚可访问的内部备注添加附件。')
        if quota.used_bytes + quota.reserved_bytes + size_bytes > quota.limit_bytes:
            raise MediaCapacityError('当前工作区的附件容量不足。')
        try:
            free = shutil.disk_usage(volume.root_path).free
            headroom = _option('CONVERSATIONS_MEDIA_HEADROOM_BYTES', 64 * 1024**2, 0)
            if free < volume.reserved_bytes + size_bytes + headroom:
                raise MediaCapacityError('附件所在磁盘的可用空间不足。')
            if hasattr(os, 'statvfs'):
                sample = os.statvfs(volume.root_path)
                if sample.f_files and sample.f_favail < volume.reserved_files * 2 + 2:
                    raise MediaCapacityError('附件所在磁盘的可用文件数不足。')
        except OSError:
            raise MediaStorageError('无法读取附件存储余量。') from None
        quota.reserved_bytes += size_bytes
        volume.reserved_bytes += size_bytes
        volume.reserved_files += 1
        quota.save(update_fields=['reserved_bytes'])
        volume.save(update_fields=['reserved_bytes', 'reserved_files'])
        if received_attachment is not None:
            attachment.filename, attachment.content_type = filename, content_type
            attachment.size_bytes, attachment.sha256 = size_bytes, sha256
            attachment.save(update_fields=['filename', 'content_type', 'size_bytes', 'sha256'])
        else:
            attachment = Attachment.objects.create(message=message, filename=filename, content_type=content_type,
                size_bytes=size_bytes, sha256=sha256)
        return MediaUpload.objects.create(workspace_id=context.site.pk, actor=actor, attachment=attachment,
                                          key=key, fingerprint=fingerprint)


def _locked_upload(context, upload_id):
    row = MediaUpload.objects.select_for_update(of=('self',)).select_related('attachment__message').filter(
        pk=upload_id, workspace_id=context.site.pk, actor_id=context.actor.pk).first()
    if row is None:
        raise PermissionDenied('附件任务不在当前授权范围。')
    api._locked_thread(context, row.attachment.message.conversation_id, 'conversations.reply')
    return row


def upload(context, upload_id, source):
    """One committed writer claim; never reset an unknown/interrupted writer."""
    with transaction.atomic():
        from .business_admission import require_available
        require_available()
        _locked_volume()
        row = _locked_upload(context, upload_id)
        if row.state == 'ready':
            return _readable(context, row.attachment_id)
        if row.state != 'reserved':
            raise MediaIntegrityError('附件任务已执行或中断，需核对原任务。')
        row.state = 'writing'
        row.save(update_fields=['state', 'updated_at'])
    attachment = row.attachment
    partial, final = row.pk.hex + '.part', row.pk.hex + '.blob'
    try:
        with _root_fd() as root_fd:
            fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=root_fd)
            with os.fdopen(fd, 'wb') as target:
                total = 0
                digest = hashlib.sha256()
                while True:
                    chunk = source.read(min(64 * 1024, attachment.size_bytes - total + 1))
                    if not isinstance(chunk, bytes):
                        raise MediaIntegrityError('附件输入不是字节流。')
                    if not chunk:
                        break
                    if len(chunk) > attachment.size_bytes - total:
                        raise MediaIntegrityError('附件超过预留大小。')
                    target.write(chunk)
                    total += len(chunk)
                    digest.update(chunk)
                if total != attachment.size_bytes or digest.hexdigest() != attachment.sha256:
                    raise MediaIntegrityError('附件大小或摘要不匹配。')
                target.flush()
                os.fsync(target.fileno())
                os.fchmod(target.fileno(), 0o400)
            os.link(partial, final, src_dir_fd=root_fd, dst_dir_fd=root_fd, follow_symlinks=False)
            os.unlink(partial, dir_fd=root_fd)
            os.fsync(root_fd)
        with transaction.atomic():
            volume = _locked_volume()
            quota = MediaQuota.objects.select_for_update().get(workspace_id=context.site.pk)
            current = _locked_upload(context, upload_id)
            if current.state != 'writing':
                raise MediaIntegrityError('附件任务状态已改变。')
            Attachment.objects.filter(pk=attachment.pk, status='pending', retired_at__isnull=True).update(
                storage_ref=final, status='ready')
            attachment.refresh_from_db()
            if attachment.status != 'ready' or attachment.storage_ref != final:
                raise MediaIntegrityError('附件引用状态已改变。')
            quota.reserved_bytes -= attachment.size_bytes
            quota.used_bytes += attachment.size_bytes
            volume.reserved_bytes -= attachment.size_bytes
            volume.reserved_files -= 1
            quota.save(update_fields=['reserved_bytes', 'used_bytes'])
            volume.save(update_fields=['reserved_bytes', 'reserved_files'])
            current.state = 'ready'
            current.save(update_fields=['state', 'updated_at'])
        return attachment
    except Exception as error:
        # No automatic unlink or quota release: failed writes may still own bytes.
        MediaUpload.objects.filter(pk=row.pk, state='writing').update(state='failed', failure_code=(
            'integrity_failed' if isinstance(error, MediaIntegrityError) else 'storage_or_authorization_failed'))
        if isinstance(error, (MediaStorageError, PermissionDenied)):
            raise
        raise MediaStorageError('附件写入未完成，原文件与容量预留已保留。') from None


def open_attachment(context, attachment_id):
    attachment = _readable(context, attachment_id)
    if not re.fullmatch('[a-f0-9]{32}\\.blob', attachment.storage_ref):
        raise MediaStorageError('附件存储引用无效。')
    stream = None
    try:
        with _root_fd() as root_fd:
            fd = os.open(attachment.storage_ref, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd)
            stream = os.fdopen(fd, 'rb')
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != attachment.size_bytes or info.st_nlink != 1:
                raise MediaStorageError('附件文件身份或大小已改变。')
            digest = hashlib.sha256()
            for chunk in iter(lambda: stream.read(64 * 1024), b''):
                digest.update(chunk)
            if digest.hexdigest() != attachment.sha256:
                raise MediaIntegrityError('附件内容摘要已改变。')
            stream.seek(0)
        return stream
    except Exception:
        if stream is not None:
            stream.close()
        raise
