"""Content-addressed staging for verified offline bundles, without execution."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import stat
import tempfile

from .artifacts import ArchiveLimits, BundleError, verify_bundle


class BundleStore:
    def __init__(self, root):
        # root is deployment configuration, never an upload/request filename.
        configured = Path(root)
        if configured.is_symlink():
            raise BundleError('制品目录不能是符号链接')
        self.root = configured.resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)

    def _path(self, digest):
        if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
            raise BundleError('制品摘要无效')
        return self.root / (digest + '.ncpkg')

    def _read(self, digest, limits):
        path = self._path(digest)
        try:
            if path.is_symlink():
                raise BundleError('制品不能是符号链接')
            flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
            with os.fdopen(os.open(path, flags), 'rb') as stream:
                metadata = os.fstat(stream.fileno())
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > limits.max_archive_bytes:
                    raise BundleError('制品文件类型或大小无效')
                data = stream.read(limits.max_archive_bytes + 1)
            if len(data) > limits.max_archive_bytes or hashlib.sha256(data).hexdigest() != digest:
                raise BundleError('制品存储完整性校验失败')
            return data
        except OSError as error:
            raise BundleError('制品不可读取') from error

    def load(self, digest, trust_roots, *, host_api, limits=None):
        limits = limits or ArchiveLimits()
        data = self._read(digest, limits)
        # Current trust and revocation, not a cached "verified" boolean.
        return verify_bundle(data, trust_roots, host_api=host_api, limits=limits)

    def put(self, data, trust_roots, *, host_api, limits=None):
        limits = limits or ArchiveLimits()
        verified = verify_bundle(data, trust_roots, host_api=host_api, limits=limits)
        destination = self._path(verified.package_sha256)
        descriptor, temporary = tempfile.mkstemp(prefix='.stage-', dir=self.root)
        try:
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                # Atomic publish without replacement, on the same filesystem.
                # A concurrent upload may win; it must contain identical bytes.
                os.link(temporary, destination)
            except FileExistsError:
                if self._read(verified.package_sha256, limits) != data:
                    raise BundleError('已存制品与上传内容不一致')
            if os.name != 'nt':
                directory = os.open(self.root, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            return verified
        except OSError as error:
            raise BundleError('制品暂存失败，未替换已有文件') from error
        finally:
            Path(temporary).unlink(missing_ok=True)
