"""Versioned, streaming authenticated backups. Recovery key is NEVER included.

Plain format inside AES-256-GCM: bounded JSON manifest then concatenated files.
Restore authenticates the complete ciphertext before parsing/extracting anything.
No pickle, tar links, archive extraction helpers, or executable members.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import struct
import tempfile

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from .storage import _checked_directory

MAGIC = b'SCVBACK1\n'
CHUNK = 256 * 1024
HEADER_LIMIT = 1024 * 1024


class ArchiveError(ValueError):
    pass


def sync_directory(path):
    if os.name == 'posix':
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _name(name):
    if not isinstance(name, str) or not re.fullmatch(
            r'(database\.dump|recovery\.json|media/[a-f0-9]{32}\.(blob|part))', name):
        raise ArchiveError('备份成员名称不在允许范围。')


def _key(key):
    if not isinstance(key, bytes) or len(key) != 32:
        raise ArchiveError('备份恢复密钥必须为32字节。')


def _digest(stream, limit):
    digest, count = hashlib.sha256(), 0
    while True:
        chunk = stream.read(min(CHUNK, max(1, limit - count + 1)))
        if not isinstance(chunk, bytes):
            raise ArchiveError('备份输入不是字节流。')
        if not chunk:
            break
        count += len(chunk)
        if count > limit:
            raise ArchiveError('备份内容超过已批准的总量。')
        digest.update(chunk)
    return count, digest.hexdigest()


def seal(destination, key, metadata, members, *, max_bytes):
    _key(key)
    destination = Path(destination)
    _checked_directory(destination.parent)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError('不会覆盖已有备份。')
    if type(max_bytes) is not int or max_bytes < 1 or not 1 <= len(members) <= 100000:
        raise ArchiveError('备份容量或成员数量无效。')
    rows, total = [], 0
    for name, stream in sorted(members.items()):
        _name(name)
        stream.seek(0)
        size, digest = _digest(stream, max_bytes - total)
        total += size
        stream.seek(0)
        rows.append({'name': name, 'size': size, 'sha256': digest})
    manifest = {'schema_version': 1, 'metadata': metadata, 'members': rows, 'total_bytes': total}
    header = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    if len(header) > HEADER_LIMIT:
        raise ArchiveError('备份清单过大。')
    nonce = secrets.token_bytes(12)
    encryptor = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
    encryptor.authenticate_additional_data(MAGIC + nonce)
    fd, name = tempfile.mkstemp(prefix='.backup-', dir=destination.parent)
    partial = Path(name)
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write(MAGIC + nonce)
            output.write(encryptor.update(struct.pack('!I', len(header)) + header))
            for row in rows:
                stream = members[row['name']]
                digest, count = hashlib.sha256(), 0
                while True:
                    chunk = stream.read(min(CHUNK, max(1, row['size'] - count + 1)))
                    if not chunk:
                        break
                    count += len(chunk)
                    if count > row['size']:
                        raise ArchiveError('备份源在写入时改变。')
                    digest.update(chunk)
                    output.write(encryptor.update(chunk))
                if count != row['size'] or digest.hexdigest() != row['sha256']:
                    raise ArchiveError('备份源在写入时改变。')
            output.write(encryptor.finalize())
            output.write(encryptor.tag)
            output.flush()
            os.fsync(output.fileno())
        # Hard-link publication is atomic and refuses existing/symlink targets.
        os.link(partial, destination)
        partial.unlink()
        sync_directory(destination.parent)
        return manifest
    finally:
        if partial.exists():
            partial.unlink()


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ArchiveError('备份清单含重复键。')
        result[key] = value
    return result


def unseal(source, key, destination, *, max_bytes):
    _key(key)
    source, destination = Path(source), Path(destination)
    _checked_directory(destination.parent)
    if destination.exists() or destination.is_symlink():
        raise ArchiveError('恢复只能写入新的私有目录。')
    if source.is_symlink() or not source.is_file() or source.stat().st_nlink != 1:
        raise ArchiveError('备份不是独占普通文件。')
    size = source.stat().st_size
    overhead = len(MAGIC) + 12 + 16
    if type(max_bytes) is not int or not overhead + 4 < size <= max_bytes + HEADER_LIMIT + overhead + 4:
        raise ArchiveError('备份体积无效或超过恢复配额。')
    temp_fd, temp_name = tempfile.mkstemp(prefix='.decrypt-', dir=destination.parent)
    plain = Path(temp_name)
    staging = None
    try:
        with source.open('rb') as encrypted, os.fdopen(temp_fd, 'w+b') as output:
            if encrypted.read(len(MAGIC)) != MAGIC:
                raise ArchiveError('备份版本无效。')
            nonce = encrypted.read(12)
            encrypted.seek(-16, os.SEEK_END)
            tag = encrypted.read(16)
            encrypted.seek(len(MAGIC) + 12)
            decryptor = Cipher(algorithms.AES(key), modes.GCM(nonce, tag)).decryptor()
            decryptor.authenticate_additional_data(MAGIC + nonce)
            remaining = size - overhead
            while remaining:
                chunk = encrypted.read(min(CHUNK, remaining))
                if not chunk:
                    raise ArchiveError('备份被截断。')
                remaining -= len(chunk)
                output.write(decryptor.update(chunk))
            output.write(decryptor.finalize())  # Authentication precedes parsing.
            output.flush()
            output.seek(0)
            raw_length = output.read(4)
            if len(raw_length) != 4:
                raise ArchiveError('备份清单缺失。')
            length = struct.unpack('!I', raw_length)[0]
            if not 1 <= length <= HEADER_LIMIT:
                raise ArchiveError('备份清单大小无效。')
            manifest = json.loads(output.read(length), object_pairs_hook=_unique)
            if (set(manifest) != {'schema_version', 'metadata', 'members', 'total_bytes'}
                    or type(manifest['schema_version']) is not int or manifest['schema_version'] != 1
                    or not isinstance(manifest['members'], list) or not 1 <= len(manifest['members']) <= 100000):
                raise ArchiveError('备份清单结构无效。')
            names, total = set(), 0
            for row in manifest['members']:
                if not isinstance(row, dict) or set(row) != {'name', 'size', 'sha256'}:
                    raise ArchiveError('备份成员结构无效。')
                _name(row['name'])
                if (row['name'] in names or type(row['size']) is not int or row['size'] < 0
                        or not re.fullmatch('[a-f0-9]{64}', row['sha256'])):
                    raise ArchiveError('备份成员摘要或大小无效。')
                names.add(row['name'])
                total += row['size']
            if total > max_bytes or total != manifest['total_bytes'] or output.tell() + total != size - overhead:
                raise ArchiveError('备份总量或尾部无效。')
            staging = Path(tempfile.mkdtemp(prefix='.restore-', dir=destination.parent))
            for row in manifest['members']:
                path = staging / row['name']
                path.parent.mkdir(mode=0o700, exist_ok=True)
                digest, remaining = hashlib.sha256(), row['size']
                with path.open('xb') as member:
                    path.chmod(0o600)
                    while remaining:
                        chunk = output.read(min(CHUNK, remaining))
                        if not chunk:
                            raise ArchiveError('备份成员被截断。')
                        remaining -= len(chunk)
                        digest.update(chunk)
                        member.write(chunk)
                    member.flush()
                    os.fsync(member.fileno())
                if digest.hexdigest() != row['sha256']:
                    raise ArchiveError('备份成员校验失败。')
        if (staging / 'media').exists():
            sync_directory(staging / 'media')
        sync_directory(staging)
        staging.rename(destination)
        staging = None
        sync_directory(destination.parent)
        return manifest
    except (InvalidTag, ValueError, KeyError, TypeError, OSError) as error:
        if isinstance(error, ArchiveError):
            raise
        raise ArchiveError('备份认证或恢复校验失败，未执行数据库恢复。') from None
    finally:
        plain.unlink(missing_ok=True)
        if staging is not None:
            shutil.rmtree(staging)
