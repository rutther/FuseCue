"""Signed offline service source and wheel bundle; no payload code is executed.

The publisher trust anchor comes from deployment administration, never from the
archive. Image references are immutable registry digests. Building/loading OCI
images and approving a production publisher remain separate release steps.
"""
from dataclasses import dataclass
import ctypes
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tempfile
import zipfile
from packaging.utils import parse_wheel_filename,canonicalize_name
from packaging.version import Version,InvalidVersion
from .release import DOMAIN as SOURCE_DOMAIN, release_document, verify_release, _inventory
from .storage import _checked_directory
from .signatures import canonical, verify_ed25519

DOMAIN = b'SiteOS.Conversations.Distribution.v1\0'
MAX_BYTES = 512 * 1024 * 1024
MAX_FILES = 2048


def _path(name):
    if (not isinstance(name, str) or len(name) > 240 or '\\' in name or ':' in name
            or name.startswith('/') or str(PurePosixPath(name)) != name):
        raise ValueError('发行文件路径无效。')
    for part in name.split('/'):
        if (part in ('.', '..') or not re.fullmatch('[A-Za-z0-9_-][A-Za-z0-9_.+-]*', part)
                or part.endswith('.') or part.split('.')[0].upper() in
                {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)), *(f'LPT{i}' for i in range(1, 10))}):
            raise ValueError('发行文件名称无效。')
    return name


def _images(images):
    if (not isinstance(images, dict) or set(images) != {'python', 'postgres'} or any(
            not isinstance(ref, str) or not re.fullmatch(r'[a-z0-9][a-z0-9./_-]{0,180}@sha256:[a-f0-9]{64}', ref)
            for ref in images.values())):
        raise ValueError('基础镜像必须使用固定仓库摘要。')


def _source_requirements(body):
    if not isinstance(body,bytes) or not 1<=len(body)<=65536:
        raise ValueError('发行源码缺少完整、有限的依赖合同。')
    expected={}
    try:
        for line in body.decode('utf-8').splitlines():
            if not line.strip() or line.lstrip().startswith('#'):continue
            pieces=line.split();match=re.fullmatch(r'([A-Za-z0-9][A-Za-z0-9_.-]*)==([^ ;]+)',pieces[0])
            if not match or len(pieces)<2 or any(not re.fullmatch('--hash=sha256:[a-f0-9]{64}',part) for part in pieces[1:]):
                raise ValueError()
            name=canonicalize_name(match[1])
            if name in expected or len(expected)>=128:raise ValueError()
            expected[name]=(Version(match[2]),{part.removeprefix('--hash=sha256:') for part in pieces[1:]})
        if not expected:raise ValueError()
        return expected
    except (UnicodeError,ValueError,InvalidVersion,IndexError):
        raise ValueError('源码依赖必须逐项固定版本与SHA256，不能含未审查的索引、标记或安装参数。') from None


def _linux312(tags):
    for tag in tags:
        platform=tag.platform
        manylinux=re.fullmatch(r'manylinux_2_(\d+)_x86_64',platform)
        native=(platform in ('linux_x86_64','manylinux1_x86_64','manylinux2010_x86_64','manylinux2014_x86_64')
                or manylinux is not None and int(manylinux[1])<=39)
        if platform=='any' and tag.interpreter in ('py3','py312','cp312') and tag.abi=='none':return True
        if native:
            abi3=re.fullmatch(r'cp3(\d+)',tag.interpreter)
            if ((tag.interpreter=='cp312' and tag.abi in ('cp312','none'))
                    or tag.interpreter in ('py3','py312') and tag.abi=='none'
                    or tag.abi=='abi3' and abi3 and 2<=int(abi3[1])<=12):return True
    return False


def _wheel_lock(payload,*,contract=None):
    rows, packages = [], set()
    expected=_source_requirements(contract) if contract is not None else None
    for path, body in sorted(payload.items()):
        if not path.startswith('wheels/'):
            continue
        if path.count('/') != 1 or not path.endswith('.whl'):
            raise ValueError('依赖只允许wheel文件。')
        try:
            name, version, _, tags = parse_wheel_filename(path.split('/')[1])
        except ValueError:
            raise ValueError('wheel名称无效。') from None
        if name in packages or not tags:
            raise ValueError('依赖重复或wheel无效。')
        digest=hashlib.sha256(body).hexdigest()
        if expected is not None and (name not in expected or version!=expected[name][0]
                or digest not in expected[name][1] or not _linux312(tags)):
            raise ValueError('离线依赖的包名、版本、摘要或Linux CPython3.12平台与源码合同不一致。')
        packages.add(name)
        rows.append(f'{name}=={version} --hash=sha256:{digest}\n')
    if not rows:
        raise ValueError('发行物缺少离线依赖。')
    if expected is not None and packages!=set(expected):
        raise ValueError('离线依赖不完整，缺少源码明确要求的组件：'+', '.join(sorted(set(expected)-packages)))
    return ''.join(rows).encode()


def _read_regular(path):
    row = path.lstat()
    if not stat.S_ISREG(row.st_mode) or row.st_nlink != 1 or row.st_size > 64 * 1024 * 1024:
        raise ValueError('发行物只允许有限大小的独立普通文件。')
    return path.read_bytes()


def build_bundle(source, wheels, output, *, version, images, signing_key, required_bytes, capabilities=None):
    source, wheels, output = Path(source), Path(wheels), Path(output)
    _images(images)
    _checked_directory(wheels)
    files, _ = _inventory(source)
    payload = {'source/' + name: _read_regular(source / name) for name in files}
    contract=payload.get('source/requirements-source.txt')
    if contract is None:raise ValueError('新发行包必须携带源码固定的完整依赖合同。')
    for path in wheels.iterdir():
        payload[_path('wheels/' + path.name)] = _read_regular(path)
    payload['requirements.lock'] = _wheel_lock(payload,contract=contract)
    document = release_document(source, version=version, required_bytes=required_bytes,capabilities=capabilities)
    payload['release.json'] = document
    payload['release.sig'] = signing_key.sign(SOURCE_DOMAIN + document)
    if len(payload) > MAX_FILES or sum(map(len, payload.values())) > MAX_BYTES:
        raise ValueError('发行物超出大小限制。')
    manifest = canonical({'schema_version': 2, 'id': 'siteos.conversations-distribution',
        'version': version, 'target': 'linux-amd64-cpython312', 'images': images,
        'files': {name: {'size': len(body), 'sha256': hashlib.sha256(body).hexdigest()}
                  for name, body in sorted(payload.items())}})
    if len(manifest) > 512 * 1024:
        raise ValueError('发行清单超出大小限制。')
    _checked_directory(output.parent)
    # Exclusive creation: never overwrite a previous candidate or evidence.
    with output.open('xb') as stream:
        with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            for name, body in sorted({**payload, 'bundle.json': manifest,
                                     'bundle.sig': signing_key.sign(DOMAIN + manifest)}.items()):
                entry = zipfile.ZipInfo(_path(name), date_time=(2026, 1, 1, 0, 0, 0))
                entry.external_attr = (stat.S_IFREG | 0o444) << 16
                archive.writestr(entry, body, compress_type=zipfile.ZIP_DEFLATED)
        stream.flush()
        os.fsync(stream.fileno())
    return hashlib.sha256(manifest).hexdigest()


@dataclass(frozen=True)
class InstalledBundle:
    root: Path
    digest: str
    release: object
    images: dict


def _publish(source, target):
    if os.name == 'nt':
        os.rename(source, target)  # Windows rename never replaces a directory.
    elif os.name == 'posix':
        libc = ctypes.CDLL(None, use_errno=True)
        if not hasattr(libc, 'renameat2'):
            raise ValueError('目标系统不支持安全的发行目录发布。')
        rename = libc.renameat2
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1):
            raise OSError(ctypes.get_errno(), '发行目录发布失败。')
    else:
        raise ValueError('目标系统不受支持。')


def unpack_bundle(path, destination, publisher_key, *, verifier=verify_ed25519):
    """Authenticate and check the entire bounded archive before writing payloads."""
    path, destination = Path(path), Path(destination)
    _checked_directory(destination.parent)
    if os.path.lexists(destination):
        raise ValueError('目标发行目录已存在。')
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
        raise ValueError('发行包不是受控普通文件。')
    try:
        with zipfile.ZipFile(path) as archive:
            entries, seen, total = {}, set(), 0
            if len(archive.infolist()) > MAX_FILES + 2:
                raise ValueError('发行包文件过多。')
            for entry in archive.infolist():
                name = _path(entry.filename)
                kind = stat.S_IFMT(entry.external_attr >> 16)
                if name.casefold() in seen or kind not in (0, stat.S_IFREG) or entry.flag_bits & 1:
                    raise ValueError('发行包包含重复、链接或加密条目。')
                seen.add(name.casefold())
                total += entry.file_size
                if total > MAX_BYTES or entry.file_size > 64 * 1024 * 1024:
                    raise ValueError('发行包解压大小超出限制。')
                entries[name] = entry
            if not {'bundle.json', 'bundle.sig'} <= set(entries) or entries['bundle.json'].file_size > 512 * 1024 or entries['bundle.sig'].file_size != 64:
                raise ValueError('发行包缺少有效签名。')
            document, signature = archive.read('bundle.json'), archive.read('bundle.sig')
            verifier(DOMAIN + document, signature, publisher_key)
            manifest = json.loads(document)
            if (not isinstance(manifest, dict) or canonical(manifest) != document or set(manifest) !=
                    {'schema_version', 'id', 'version', 'target', 'images', 'files'}
                    or type(manifest['schema_version']) is not int or manifest['schema_version'] not in (1,2)
                    or manifest['id'] != 'siteos.conversations-distribution' or manifest['target'] != 'linux-amd64-cpython312'
                    or not isinstance(manifest['files'], dict)
                    or set(manifest['files']) != set(entries) - {'bundle.json', 'bundle.sig'}):
                raise ValueError('发行清单合同无效。')
            _images(manifest['images'])
            payload = {}
            for name, expected in manifest['files'].items():
                if (not isinstance(expected, dict) or set(expected) != {'size', 'sha256'}
                        or type(expected['size']) is not int or expected['size'] != entries[name].file_size
                        or not isinstance(expected['sha256'], str) or not re.fullmatch('[a-f0-9]{64}', expected['sha256'])
                        or not (name.startswith('source/') or name.startswith('wheels/') or name in {'release.json', 'release.sig', 'requirements.lock'})):
                    raise ValueError('发行文件合同无效。')
                body = archive.read(name)
                if hashlib.sha256(body).hexdigest() != expected['sha256']:
                    raise ValueError('发行文件摘要不匹配。')
                payload[name] = body
            required={'release.json','release.sig','requirements.lock','source/manage.py'}
            if manifest['schema_version']==2:required.add('source/requirements-source.txt')
            if not required<=set(payload) or payload['requirements.lock'] != _wheel_lock(payload,contract=payload.get('source/requirements-source.txt')):
                raise ValueError('发行包缺少源码或完整依赖锁定。')
        staging = Path(tempfile.mkdtemp(prefix='.conversations-release-', dir=destination.parent))
        try:
            for name, body in payload.items():
                target = staging / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open('xb') as stream:
                    stream.write(body)
                    stream.flush()
                    os.fsync(stream.fileno())
            release = verify_release(staging / 'source', payload['release.json'], payload['release.sig'], publisher_key, verifier=verifier)
            if release.version != manifest['version']:
                raise ValueError('源码版本与发行包不一致。')
            _publish(staging, destination)
        finally:
            if staging.exists():
                shutil.rmtree(staging)
        release = verify_release(destination / 'source', payload['release.json'], payload['release.sig'], publisher_key, verifier=verifier)
        return InstalledBundle(destination, hashlib.sha256(document).hexdigest(), release, manifest['images'])
    except (zipfile.BadZipFile, KeyError, TypeError, UnicodeError) as error:
        raise ValueError('发行包无法验证。') from error
