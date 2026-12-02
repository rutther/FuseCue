"""Read-only startup policy for new processes, before Django app population."""
from __future__ import annotations

import base64
import binascii
from importlib import metadata
import os
from pathlib import Path, PurePosixPath
import platform
import re
import sys

from packaging.utils import canonicalize_name
from packaging.version import Version, InvalidVersion

from .artifacts import BundleError, KEY_ID, TrustRoot, _identifier, _object
from .generations import GenerationStore, _link, _read_regular

HOST_API = '1.1.0'


def load_trust_roots(path):
    if path is None:
        raise BundleError('未配置部署级受信发布者文件')
    document = _object(_read_regular(Path(path), 256 * 1024), '受信发布者')
    if (set(document) != {'schema_version', 'publishers'} or type(document['schema_version']) is not int
            or document['schema_version'] != 1 or not isinstance(document['publishers'], dict)
            or len(document['publishers']) > 64):
        raise BundleError('受信发布者配置无效')
    roots = {}
    for key_id, value in document['publishers'].items():
        if (not KEY_ID.fullmatch(key_id) or not isinstance(value, dict)
                or set(value) != {'public_key', 'revoked', 'allowed_plugin_ids'}
                or type(value['revoked']) is not bool or not isinstance(value['public_key'], str)):
            raise BundleError('发布者字段无效或包含非公开密钥字段')
        try:
            public = base64.b64decode(value['public_key'], validate=True)
        except (ValueError, binascii.Error) as error:
            raise BundleError('发布者公钥编码无效') from error
        if len(public) != 32:
            raise BundleError('发布者公钥必须是32字节Ed25519公钥')
        allowed = value['allowed_plugin_ids']
        if allowed is not None:
            if not isinstance(allowed, list) or len(allowed) > 128:
                raise BundleError('发布者插件范围无效')
            for plugin_id in allowed:
                _identifier(plugin_id)
            if len(set(allowed)) != len(allowed):
                raise BundleError('发布者插件范围重复')
        roots[key_id] = TrustRoot(public, value['revoked'], tuple(allowed) if allowed is not None else None)
    return roots


def host_environment(requirements_file, *, source_root=None):
    """Derive versions and protected imports from the actual frozen host lock."""
    versions = {}
    imports = set()
    body = _read_regular(Path(requirements_file), 128 * 1024)
    try:
        lines = body.decode('utf-8').splitlines()
    except UnicodeError as error:
        raise BundleError('宿主依赖锁不是UTF-8文件') from error
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        match = re.fullmatch(r'([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s]+)', line)
        if not match:
            raise BundleError('宿主依赖锁必须使用精确版本，不能包含远端或构建指令')
        name, expected = match.groups()
        name = canonicalize_name(name)
        if name in versions:
            raise BundleError('宿主依赖锁包含重复发行包')
        try:
            installed = metadata.distribution(name)
            if Version(installed.version) != Version(expected):
                raise BundleError('宿主依赖与冻结版本不一致：' + name)
        except (metadata.PackageNotFoundError, InvalidVersion) as error:
            raise BundleError('宿主依赖缺失或版本无效：' + name) from error
        versions[name] = installed.version
        entries = installed.files
        if entries is None:
            raise BundleError('宿主依赖缺少可核对的安装文件记录：' + name)
        for entry in entries:
            parts = PurePosixPath(str(entry).replace('\\', '/')).parts
            if not parts:
                continue
            top = parts[0]
            if top.endswith(('.py', '.pyd', '.so')):
                top = top.split('.')[0]
            if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', top):
                imports.add(top)
    if source_root is not None:
        for path in Path(source_root).iterdir():
            name = path.stem if path.suffix == '.py' else path.name
            # Reserve possible namespace packages too. Do not traverse unrelated
            # private directories (e.g. a separately owned PG data mount).
            if (path.suffix == '.py' or path.is_dir()) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name):
                imports.add(name)
    return versions, frozenset(imports)


def bootstrap_runtime(root, trust_file, requirements_file, *, candidate=None, host_api=HOST_API, source_root=None):
    root = Path(root)
    if not root.is_absolute() or _link(root):
        raise BundleError('插件运行目录必须是部署配置的绝对普通目录')
    pointer = root / 'current.json'
    if candidate is None and not pointer.exists() and not _link(pointer):
        return None
    roots = load_trust_roots(trust_file)
    versions, imports = host_environment(requirements_file, source_root=source_root)
    policy = dict(trust_roots=roots, host_api=host_api, host_versions=versions,
                  host_imports=imports, python_version=platform.python_version())
    store = GenerationStore(root)
    return store.current(**policy) if candidate is None else store.load(candidate, **policy)


def activate_import_path(info):
    if info is None:
        return ()
    from django.apps import apps
    if apps.loading or apps.apps_ready or apps.ready:
        raise BundleError('插件代码只能在新的Django进程启动前加载')
    # These directories are immutable and verified on the next startup too.
    # Bytecode caches belong outside them; do not create unrecorded code files.
    sys.dont_write_bytecode = True
    path = str(info.packages_dir)
    if path not in sys.path:
        sys.path.insert(0, path)
    return info.django_apps
