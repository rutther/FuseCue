"""Offline first-party source builder. Reads files; never imports plugin code.

This intentionally supports a single pure-Python package with bundled templates
and SQL. It does not invoke arbitrary build backends, pip, or network resolution.
The signed outer artifact remains the only deployable unit.
"""
import base64
import csv
import hashlib
import io
import json
from pathlib import Path
import re
import stat
import tomllib
import zipfile

from packaging.utils import canonicalize_name
from packaging.version import Version

from .artifacts import ArchiveLimits, BundleError
from .builder import build_bundle
from .wheels import inspect_wheel


def _archive(files):
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_STORED, allowZip64=False) as archive:
        for name, body in sorted(files.items()):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(info, body)
    return output.getvalue()


def _header(value):
    if not isinstance(value, str) or not value or len(value) > 500 or any(char in value for char in '\r\n\x00'):
        raise BundleError('构建元数据字段无效。')
    return value


def _read_tree(root, allowed, limits):
    result = {}
    total = 0
    for item in sorted(root.rglob('*')):
        if item.is_symlink() or (hasattr(item, 'is_junction') and item.is_junction()):
            raise BundleError('源码包不允许链接或目录联接。')
        relative = item.relative_to(root)
        if '__pycache__' in relative.parts or not item.is_file():
            continue
        if item.suffix not in allowed:
            raise BundleError('源码包包含未声明类型的文件：' + relative.as_posix())
        if item.stat().st_size > limits.max_file_bytes or len(result) >= limits.max_files - 4:
            raise BundleError('源码包超出文件限额。')
        body = item.read_bytes()
        total += len(body)
        if len(body) > limits.max_file_bytes or total > limits.max_expanded_bytes:
            raise BundleError('源码包超出大小限额。')
        result[relative.as_posix()] = body
    return result


def build_source_bundle(source, *, signing_key, key_id, host_api, limits=None):
    limits = limits or ArchiveLimits()
    source = Path(source).resolve(strict=True)
    try:
        project = tomllib.loads((source / 'pyproject.toml').read_text('utf-8'))
        descriptor = json.loads((source / 'plugin.json').read_text('utf-8'))
        metadata = project['project']
        package = project['tool']['siteos']['package']
        if not isinstance(package, str) or not re.fullmatch(r'[a-z][a-z0-9_]*', package):
            raise BundleError('构建包名无效。')
        name, version = _header(metadata['name']), _header(metadata['version'])
        python_requires = _header(metadata['requires-python'])
        requirements = [_header(value) for value in metadata.get('dependencies', [])]
        if Version(version) != Version(descriptor['version']) or descriptor.get('wheel_files') or descriptor.get('files'):
            raise BundleError('源码描述必须使用一致版本且不能预填载荷摘要。')
        # Resolved source and asset directories must remain under this source.
        code_root = source / 'src' / package
        if not code_root.resolve(strict=True).is_relative_to(source) or code_root.is_symlink():
            raise BundleError('源码目录越界。')
        files = {package + '/' + name: body for name, body in
                 _read_tree(code_root, {'.py', '.html', '.txt', '.sql', '.json'}, limits).items()}
        if package + '/__init__.py' not in files:
            raise BundleError('源码缺少Python包入口。')
        distribution = canonicalize_name(name).replace('-', '_')
        version = str(Version(version))
        dist_info = f'{distribution}-{version}.dist-info'
        headers = f'Metadata-Version: 2.3\nName: {name}\nVersion: {version}\nRequires-Python: {python_requires}\n'
        headers += ''.join(f'Requires-Dist: {value}\n' for value in requirements)
        files[dist_info + '/METADATA'] = headers.encode('utf-8')
        files[dist_info + '/WHEEL'] = b'Wheel-Version: 1.0\nGenerator: siteos-first-party-v1\nRoot-Is-Purelib: true\nTag: py3-none-any\n'
        record = io.StringIO(newline='')
        writer = csv.writer(record, lineterminator='\n')
        for path, body in sorted(files.items()):
            digest = base64.urlsafe_b64encode(hashlib.sha256(body).digest()).rstrip(b'=').decode('ascii')
            writer.writerow([path, 'sha256=' + digest, len(body)])
        writer.writerow([dist_info + '/RECORD', '', ''])
        files[dist_info + '/RECORD'] = record.getvalue().encode('utf-8')
        wheel_name = f'{distribution}-{version}-py3-none-any.whl'
        wheel = _archive(files)
        inspect_wheel(wheel, wheel_name, limits=limits)
        wheel_path = 'wheels/' + wheel_name
        payload = {wheel_path: wheel}
        assets = source / 'assets'
        if assets.exists():
            if not assets.resolve(strict=True).is_relative_to(source) or assets.is_symlink():
                raise BundleError('资源目录越界。')
            payload.update({'assets/' + path: body for path, body in
                            _read_tree(assets, {'.css', '.js', '.png', '.jpg', '.jpeg', '.webp', '.woff2'}, limits).items()})
        return build_bundle({**descriptor, 'wheel_files': [wheel_path]}, payload,
                            signing_key=signing_key, key_id=key_id, host_api=host_api, limits=limits)
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise BundleError('源码包结构或构建描述无效。') from error
