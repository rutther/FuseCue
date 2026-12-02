"""Immutable runtime directories and an OS-level installer lock.

All code comes from reverified bundles. This module never imports plugin code,
changes Django's live registry, migrates a database, or restarts a service.
The lifecycle executor coordinates these files with its fenced durable journal.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path, PurePosixPath
import stat
import tempfile

from .artifacts import BundleError, _object, canonical_json
from .dependencies import plan_install
from .storage import BundleStore
from .wheels import validate_generation_wheels


class InstallerBusy(BundleError):
    pass


def _link(path):
    return path.is_symlink() or getattr(path, 'is_junction', lambda: False)()


def _read_regular(path, maximum):
    try:
        if _link(path):
            raise BundleError('运行文件不能是链接')
        flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
        with os.fdopen(os.open(path, flags), 'rb') as stream:
            metadata = os.fstat(stream.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > maximum:
                raise BundleError('运行文件类型或大小无效')
            body = stream.read(maximum + 1)
        if len(body) > maximum:
            raise BundleError('运行文件大小超限')
        return body
    except OSError as error:
        raise BundleError('运行文件不可读取') from error


def _sync_directory(path):
    if os.name != 'nt':
        descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _write_new(path, body):
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0)
    with os.fdopen(os.open(path, flags, 0o644), 'wb') as stream:
        stream.write(body)
        stream.flush()
        os.fsync(stream.fileno())
    path.chmod(0o444)
    _sync_directory(path.parent)


@dataclass
class InstallerLock:
    root: Path
    descriptor: int
    pid: int
    held: bool = True

    def require(self, root):
        if not self.held or self.root != root or self.pid != os.getpid():
            raise InstallerBusy('安装器锁不属于当前执行进程')
        os.fstat(self.descriptor)


@dataclass(frozen=True)
class GenerationInfo:
    number: int
    packages_dir: Path
    django_apps: tuple[str, ...]
    bundles: tuple
    manifest_sha256: str


class GenerationStore:
    def __init__(self, root):
        configured = Path(root)
        if _link(configured):
            raise BundleError('运行根目录不能是链接')
        self.root = configured.resolve()
        self.root.mkdir(mode=0o755, parents=True, exist_ok=True)
        self.bundles = BundleStore(self.root / 'artifacts')
        self.generations = self.root / 'generations'
        if _link(self.generations):
            raise BundleError('运行代次目录不能是链接')
        self.generations.mkdir(mode=0o755, exist_ok=True)

    @contextmanager
    def exclusive(self):
        path = self.root / '.installer.lock'
        if _link(path):
            raise BundleError('安装器锁不能是链接')
        flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
        descriptor = os.open(path, flags, 0o600)
        token = None
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise BundleError('安装器锁必须是普通文件')
            if os.fstat(descriptor).st_size == 0:
                os.write(descriptor, b'\x00')
                os.fsync(descriptor)
            os.lseek(descriptor, 0, os.SEEK_SET)
            try:
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (OSError, BlockingIOError) as error:
                raise InstallerBusy('另一个安装器仍持有部署锁') from error
            token = InstallerLock(self.root, descriptor, os.getpid())
            yield token
        finally:
            if token is not None:
                token.held = False
                os.lseek(descriptor, 0, os.SEEK_SET)
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                # POSIX flock is released by the last close, not explicit
                # LOCK_UN: a surviving inherited child must keep the fence.
            os.close(descriptor)

    def _directory(self, number):
        if type(number) is not int or not 1 <= number < 2**63:
            raise BundleError('运行代次编号无效')
        path = self.generations / f'g{number:08d}'
        if _link(path):
            raise BundleError('运行代次不能是链接')
        return path

    def _material(self, bundles, *, host_api, host_versions, host_imports, python_version):
        selected = plan_install({}, bundles, host_api=host_api).target
        wheels = validate_generation_wheels(selected, host_versions=host_versions,
                                            host_imports=host_imports, python_version=python_version)
        files = {}
        for wheel in wheels:
            for name, body in wheel.files:
                files['packages/' + name] = body
        for bundle in selected:
            for name in bundle.file_names:
                if name not in bundle.manifest['wheel_files']:
                    files['resources/' + bundle.plugin_id + '/' + name] = bundle.file_bytes(name)
        apps = tuple(app for bundle in selected for app in bundle.manifest['django_apps'])
        return selected, files, apps

    def prepare(self, lock, number, bundles, *, trust_roots, **policy):
        lock.require(self.root)
        # Recheck bytes, signatures and revocation, even for a VerifiedBundle
        # supplied by a previous preflight or another process.
        verified = [self.bundles.load(bundle.package_sha256, trust_roots, host_api=policy['host_api']) for bundle in bundles]
        selected, files, _ = self._material(verified, **policy)
        descriptor = {
            'schema_version': 1, 'generation': number, 'host_api': policy['host_api'],
            'artifacts': {bundle.plugin_id: bundle.package_sha256 for bundle in selected},
            'files': {name: hashlib.sha256(body).hexdigest() for name, body in files.items()},
        }
        directory = self._directory(number)
        try:
            # Exclusive creation; partial attempts are never accepted or
            # overwritten. Recovery allocates a new journalled generation.
            directory.mkdir(mode=0o755)
            (directory / 'packages').mkdir(mode=0o755)
            for name, body in sorted(files.items()):
                lock.require(self.root)
                _write_new(directory.joinpath(*PurePosixPath(name).parts), body)
            _write_new(directory / 'generation.json', canonical_json(descriptor))
            _sync_directory(directory)
            _sync_directory(self.generations)
        except OSError as error:
            raise BundleError('运行代次写入失败或已存在，需要核对恢复') from error
        return self.load(number, trust_roots=trust_roots, **policy)

    def load(self, number, *, trust_roots, **policy):
        directory = self._directory(number)
        body = _read_regular(directory / 'generation.json', 2 * 1024 * 1024)
        descriptor = _object(body, '运行代次')
        if (set(descriptor) != {'schema_version', 'generation', 'host_api', 'artifacts', 'files'}
                or type(descriptor['schema_version']) is not int or descriptor['schema_version'] != 1
                or type(descriptor['generation']) is not int or descriptor['generation'] != number
                or descriptor['host_api'] != policy['host_api'] or canonical_json(descriptor) != body
                or not isinstance(descriptor['artifacts'], dict) or len(descriptor['artifacts']) > 128):
            raise BundleError('运行代次清单无效')
        bundles = [self.bundles.load(digest, trust_roots, host_api=policy['host_api']) for digest in descriptor['artifacts'].values()]
        selected, files, apps = self._material(bundles, **policy)
        if {bundle.plugin_id: bundle.package_sha256 for bundle in selected} != descriptor['artifacts']:
            raise BundleError('运行代次与制品身份不一致')
        expected = {name: hashlib.sha256(value).hexdigest() for name, value in files.items()}
        if descriptor['files'] != expected:
            raise BundleError('运行代次文件清单与签名载荷不一致')
        observed = set()
        allowed_directories = {'packages'}
        for name in expected:
            allowed_directories.update('/'.join(name.split('/')[:index]) for index in range(1, len(name.split('/'))))
        for folder, directories, filenames in os.walk(directory, followlinks=False):
            for name in directories:
                path = Path(folder) / name
                if _link(path) or path.relative_to(directory).as_posix() not in allowed_directories:
                    raise BundleError('运行代次包含未声明目录或链接')
            for name in filenames:
                path = Path(folder) / name
                relative = path.relative_to(directory).as_posix()
                if relative == 'generation.json':
                    continue
                if relative not in expected:
                    raise BundleError('运行代次包含未声明文件')
                data = _read_regular(path, len(files[relative]))
                if hashlib.sha256(data).hexdigest() != expected[relative]:
                    raise BundleError('运行代次文件完整性校验失败')
                observed.add(relative)
        if observed != set(expected):
            raise BundleError('运行代次缺少已声明文件')
        return GenerationInfo(number, directory / 'packages', apps, selected, hashlib.sha256(body).hexdigest())

    def _pointer(self):
        path = self.root / 'current.json'
        if not path.exists() and not _link(path):
            return None
        body = _read_regular(path, 8192)
        pointer = _object(body, '运行指针')
        if (set(pointer) != {'schema_version', 'generation', 'manifest_sha256'}
                or type(pointer['schema_version']) is not int or pointer['schema_version'] != 1
                or canonical_json(pointer) != body):
            raise BundleError('运行指针格式无效')
        self._directory(pointer['generation'])
        return pointer

    def current(self, **policy):
        pointer = self._pointer()
        if pointer is None:
            return None
        info = self.load(pointer['generation'], **policy)
        if pointer['manifest_sha256'] != info.manifest_sha256:
            raise BundleError('运行指针与代次清单不一致')
        return info

    def publish(self, lock, info, *, expected_current, **policy):
        lock.require(self.root)
        checked = self.load(info.number, **policy)
        if checked.manifest_sha256 != info.manifest_sha256:
            raise BundleError('待发布运行代次已经改变')
        previous = self._pointer()
        if (previous['generation'] if previous else None) != expected_current:
            raise BundleError('运行指针已变化，拒绝过期切换')
        descriptor, temporary = tempfile.mkstemp(prefix='.pointer-', dir=self.root)
        try:
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write(canonical_json({'schema_version': 1, 'generation': info.number,
                                             'manifest_sha256': info.manifest_sha256}))
                stream.flush()
                os.fsync(stream.fileno())
            lock.require(self.root)
            os.replace(temporary, self.root / 'current.json')
            _sync_directory(self.root)
        finally:
            Path(temporary).unlink(missing_ok=True)
