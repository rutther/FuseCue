"""Inspect pure-Python wheels without importing, pip, extraction, or network.

This first release deliberately supports py3-none-any purelib wheels only.
Python requirements resolve against the frozen host lock plus the complete
selected plugin wheel set. There are no implicit downloads or build hooks.
"""
from __future__ import annotations

import base64
import csv
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
import hashlib
import io
from pathlib import PurePosixPath
import re
import zipfile
import zlib

from packaging.requirements import Requirement, InvalidRequirement
from packaging.specifiers import SpecifierSet, InvalidSpecifier
from packaging.tags import Tag
from packaging.utils import canonicalize_name, parse_wheel_filename, InvalidWheelFilename
from packaging.version import Version, InvalidVersion

from .artifacts import ArchiveLimits, BundleError, RESERVED_IMPORTS, _inspect_eocd, _inspect_entries


@dataclass(frozen=True)
class WheelPayload:
    distribution: str
    version: str
    import_roots: tuple[str, ...]
    requirements: tuple[str, ...]
    python_requires: str
    files: tuple[tuple[str, bytes], ...]


def _header(message, name):
    values = message.get_all(name, [])
    if len(values) != 1 or not str(values[0]).strip():
        raise BundleError('wheel元数据缺少或重复字段：' + name)
    return str(values[0]).strip()


def inspect_wheel(data, filename, *, reserved_imports=(), limits=None):
    limits = limits or ArchiveLimits()
    if not isinstance(data, bytes) or not data or len(data) > limits.max_archive_bytes:
        raise BundleError('wheel大小无效')
    try:
        distribution, version, _, tags = parse_wheel_filename(filename)
        if tags != {Tag('py3', 'none', 'any')}:
            raise BundleError('当前安装器只支持py3-none-any纯Python插件wheel')
        _inspect_eocd(data, limits)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = _inspect_entries(archive, limits)
            dist_infos = {path.split('/')[0] for path in entries if path.split('/')[0].endswith('.dist-info')}
            if len(dist_infos) != 1:
                raise BundleError('wheel必须恰好包含一个dist-info')
            dist_info = next(iter(dist_infos))
            expected_info = f'{str(distribution).replace("-", "_")}-{version}.dist-info'
            if dist_info != expected_info:
                raise BundleError('wheel文件名与dist-info不一致')
            required = {dist_info + '/' + name for name in ('METADATA', 'WHEEL', 'RECORD')}
            if not required <= entries.keys():
                raise BundleError('wheel缺少必要的元数据或RECORD')
            if any(entries[path].file_size > limits.max_manifest_bytes for path in required):
                raise BundleError('wheel元数据过大')
            contents = {path: archive.read(path) for path in entries}
    except BundleError:
        raise
    except (InvalidWheelFilename, zipfile.BadZipFile, ValueError, zlib.error, NotImplementedError) as error:
        raise BundleError('wheel归档或文件名损坏') from error
    wheel_meta = BytesParser(policy=policy.default).parsebytes(contents[dist_info + '/WHEEL'])
    metadata = BytesParser(policy=policy.default).parsebytes(contents[dist_info + '/METADATA'])
    try:
        if (wheel_meta.defects or metadata.defects or _header(wheel_meta, 'Wheel-Version') != '1.0'
                or _header(wheel_meta, 'Root-Is-Purelib').lower() != 'true'
                or wheel_meta.get_all('Tag') != ['py3-none-any']):
            raise BundleError('不支持的wheel格式或purelib声明')
        if canonicalize_name(_header(metadata, 'Name')) != distribution or Version(_header(metadata, 'Version')) != version:
            raise BundleError('wheel文件名与元数据身份不一致')
        metadata_version = Version(_header(metadata, 'Metadata-Version'))
        if not Version('2') <= metadata_version < Version('3'):
            raise BundleError('不支持的wheel元数据版本')
        python_requires = _header(metadata, 'Requires-Python')
        SpecifierSet(python_requires)
    except (InvalidVersion, InvalidSpecifier) as error:
        raise BundleError('wheel版本约束无效') from error
    record_path = dist_info + '/RECORD'
    try:
        rows = list(csv.reader(io.StringIO(contents[record_path].decode('utf-8'), newline=''), strict=True))
        indexed = {}
        for row in rows:
            if len(row) != 3 or row[0] in indexed:
                raise BundleError('wheel RECORD行无效或重复')
            indexed[row[0]] = row[1:]
        if set(indexed) != set(contents) or indexed[record_path] != ['', '']:
            raise BundleError('wheel RECORD未完整记录载荷')
        for path, body in contents.items():
            if path == record_path:
                continue
            digest = base64.urlsafe_b64encode(hashlib.sha256(body).digest()).rstrip(b'=').decode('ascii')
            if indexed[path] != ['sha256=' + digest, str(len(body))]:
                raise BundleError('wheel RECORD摘要或大小不一致')
    except (UnicodeError, csv.Error) as error:
        raise BundleError('wheel RECORD无法读取') from error
    roots = set()
    reserved = RESERVED_IMPORTS | {'sitecustomize', 'usercustomize'} | set(reserved_imports)
    for path in contents:
        parts = PurePosixPath(path).parts
        if parts[0] == dist_info:
            if path.endswith('/entry_points.txt'):
                raise BundleError('插件入口必须通过宿主清单声明')
            continue
        root = parts[0] if len(parts) > 1 else parts[0].removesuffix('.py')
        if (not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', root) or root in reserved
                or path.lower().endswith(('.pth', '.pyc', '.pyo', '.pyd', '.so', '.dll', '.exe'))
                or '__pycache__' in parts):
            raise BundleError('wheel包含宿主命名空间或不允许的安装载荷')
        roots.add(root)
    if not roots:
        raise BundleError('wheel没有插件Python模块')
    requirements = tuple(str(item) for item in metadata.get_all('Requires-Dist', []))
    for value in requirements:
        try:
            requirement = Requirement(value)
        except InvalidRequirement as error:
            raise BundleError('wheel依赖声明无效') from error
        if requirement.url or requirement.extras:
            raise BundleError('插件wheel不允许远端依赖或隐式extras')
    return WheelPayload(str(distribution), str(version), tuple(sorted(roots)), requirements,
                        python_requires, tuple(sorted(contents.items())))


def validate_generation_wheels(bundles, *, host_versions, python_version, host_imports=(), limits=None):
    """Validate all selected packages together before writing a generation."""
    limits = limits or ArchiveLimits()
    host = {canonicalize_name(name): Version(value) for name, value in host_versions.items()}
    available = dict(host)
    distributions = set()
    imports = set()
    paths = set()
    output = []
    expanded_bytes = 0
    for bundle in bundles:
        owned_files = {}
        manifest = bundle.manifest
        for path in manifest['wheel_files']:
            wheel = inspect_wheel(bundle.file_bytes(path), PurePosixPath(path).name,
                                  reserved_imports=host_imports, limits=limits)
            if wheel.distribution in available or wheel.distribution in distributions:
                raise BundleError('插件wheel禁止覆盖宿主或重复发行包')
            if set(wheel.import_roots) & imports:
                raise BundleError('不同wheel的Python模块根冲突')
            distributions.add(wheel.distribution)
            available[wheel.distribution] = Version(wheel.version)
            imports.update(wheel.import_roots)
            for filename, body in wheel.files:
                if filename.casefold() in paths:
                    raise BundleError('不同wheel安装路径冲突')
                paths.add(filename.casefold())
                expanded_bytes += len(body)
                if expanded_bytes > limits.max_expanded_bytes or len(paths) > 4096:
                    raise BundleError('运行代次展开总量超出限制')
                owned_files[filename] = wheel.version
            output.append(wheel)
        for entry in manifest['django_apps']:
            module = entry.rsplit('.', 1)[0].replace('.', '/')
            version = owned_files.get(module + '.py') or owned_files.get(module + '/__init__.py')
            if version is None or Version(version) != Version(bundle.version):
                raise BundleError('Django入口不属于当前插件版本的wheel')
    for wheel in output:
        if not SpecifierSet(wheel.python_requires).contains(Version(python_version)):
            raise BundleError('插件不兼容当前Python版本')
        for value in wheel.requirements:
            requirement = Requirement(value)
            if requirement.marker and not requirement.marker.evaluate():
                continue
            name = canonicalize_name(requirement.name)
            if name not in available or not requirement.specifier.contains(available[name]):
                raise BundleError('离线运行环境缺少兼容的锁定依赖：' + name)
    return tuple(output)
