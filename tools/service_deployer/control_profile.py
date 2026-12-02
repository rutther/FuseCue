"""Materialize an owned installer profile; never adopt foreign configuration.

The caller supplies verified source/runtime objects, not browser-selected code.
Only public receipts are returned. Root agent secrets and the dedicated Web
identity have different directories, keys and persistent state.
"""
import base64
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
from .agent import AgentLease
from .control_environment import prepare_environment, _trusted_parent
from .control_identity import account_name, ensure_identity
from .release import verify_release
from .storage import _checked_directory
from .network_policy import validate_policy


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()


def _directory(path, *, mode=0o755, uid=0, gid=0):
    if not path.exists() and not path.is_symlink():
        path.mkdir(mode=mode)
        if os.name == 'posix':
            os.chown(path, uid, gid)
        path.chmod(mode)
    _checked_directory(path)
    row = path.stat()
    if os.name == 'posix' and (row.st_uid != uid or row.st_gid != gid or stat.S_IMODE(row.st_mode) != mode):
        raise ValueError('已有安装目录的归属或权限不匹配，未接管。')


def _read(path, *, uid=0, gid=0, mode=0o600, limit=65536):
    _checked_directory(path.parent)
    row = path.lstat()
    if (not stat.S_ISREG(row.st_mode) or row.st_nlink != 1 or row.st_size > limit
            or (os.name == 'posix' and (row.st_uid != uid or row.st_gid != gid or stat.S_IMODE(row.st_mode) != mode))):
        raise ValueError('已有安装文件的类型、归属或权限不匹配。')
    return path.read_bytes()


def _file(path, body, *, uid=0, gid=0, mode=0o600):
    if path.exists() or path.is_symlink():
        if _read(path, uid=uid, gid=gid, mode=mode, limit=max(len(body), 1)) != body:
            raise ValueError('已有安装文件发生变化，未覆盖。')
    else:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
            if os.name == 'posix':
                os.fchown(stream.fileno(), uid, gid)
            os.fchmod(stream.fileno(), mode) if hasattr(os, 'fchmod') else None
        if os.name != 'posix':
            path.chmod(mode)
    return body


def _secret(path, *, uid=0, gid=0, fernet=False):
    if path.exists() or path.is_symlink():
        body = _read(path, uid=uid, gid=gid, limit=512)
        if (fernet and len(body) != 44) or (not fernet and not 64 <= len(body) <= 128):
            raise ValueError('已有安装凭据长度不匹配，未替换。')
        return body
    body = base64.urlsafe_b64encode(secrets.token_bytes(32)) if fernet else secrets.token_urlsafe(48).encode()
    return _file(path, body, uid=uid, gid=gid)


def _public_environment(path):
    """Publish only the owned venv after its own dependency/tree validation."""
    for child in (path, *path.rglob('*')):
        row = child.lstat()
        if child.is_symlink():
            continue  # prepare_environment checks allowed links; never chmod targets.
        if (not (stat.S_ISDIR(row.st_mode) or stat.S_ISREG(row.st_mode))
                or (os.name == 'posix' and (row.st_uid != 0 or row.st_mode & 0o022))):
            raise ValueError('控制环境包含非部署管理员拥有的内容。')
        mode = 0o755 if child.is_dir() or row.st_mode & 0o111 else 0o644
        if child.name == '.siteos-environment.json':
            mode = 0o600
        child.chmod(mode)


def prepare_profile(context, runtime, destination, *, instance_id, roots, port, publisher_key,
                    postgres, accounts=None, environment_builder=prepare_environment, network_policy=None,capacity=None):
    context.revalidate()
    runtime.revalidate()
    account_name(instance_id)  # Validate before any filesystem/account mutation.
    network_policy=validate_policy(network_policy) if network_policy is not None else None
    if network_policy is not None and network_policy['port']==port:
        raise ValueError('安装面板和独立业务不能占用同一端口。')
    expected_runtime = {'source_digest': context.bundle.release.digest, 'bundle_digest': context.bundle.digest,
                        'recipe_digest': context.recipe_digest, 'version': context.bundle.release.version}
    if (any(getattr(runtime, key) != value for key, value in expected_runtime.items())
            or not re.fullmatch('sha256:[a-f0-9]{64}', runtime.image_id)
            or not isinstance(publisher_key, bytes) or publisher_key != context.bundle.release.publisher_key
            or type(port) is not int or not 1024 <= port <= 65535
            or not isinstance(postgres, dict) or set(postgres) != {'image_id', 'uid', 'gid'}
            or not re.fullmatch('sha256:[a-f0-9]{64}', postgres.get('image_id', ''))
            or any(type(postgres.get(key)) is not int or not 0 < postgres[key] < 2**31
                   or postgres[key] == 10001 for key in ('uid', 'gid'))
            or not isinstance(roots, dict) or not 1 <= len(roots) <= 31 or 'program' in roots
            or any(not re.fullmatch('[A-Za-z0-9_-]{1,80}', key) for key in roots)):
        raise ValueError('安装档案的发行物、数据库或监听参数不匹配。')
    destination = Path(destination)
    if capacity is not None:
        from .capacity import validate_capacity_policy
        capacity=json.loads(_json(capacity))
        validate_capacity_policy(capacity,{'managed':{'kind':'managed'}})
        capacity_root=Path(capacity['root'])
        if capacity_root.is_relative_to(destination):raise ValueError('共享容量账本不能放在单个实例的安装根内。')
        _trusted_parent(capacity_root.parent)
    paths = [destination, *(Path(value) for value in roots.values())]
    if any(not path.is_absolute() or any(c in str(path) for c in '\r\n\x00,') for path in paths):
        raise ValueError('安装档案要求明确的绝对受控路径。')
    _trusted_parent(destination.parent)
    for value in roots.values():
        _trusted_parent(Path(value))
    binding = {'schema_version': 1, 'instance_id': instance_id, 'root': str(destination), 'port': port,
               'roots': {key: str(Path(value)) for key, value in roots.items()}, 'runtime': expected_runtime,
               'image_id': runtime.image_id, 'postgres': postgres,
               'publisher_sha256': hashlib.sha256(publisher_key).hexdigest(),
               **({'network_policy':network_policy} if network_policy is not None else {}),
               **({'capacity':capacity} if capacity is not None else {})}
    guard = AgentLease(destination.parent) if os.name == 'posix' else nullcontext()
    with guard:
        profile = destination / 'profile.json'
        if destination.exists() or destination.is_symlink():
            _checked_directory(destination)
            if not profile.exists():
                raise ValueError('已有安装目录没有归属记录，未覆盖。')
            row = json.loads(_read(profile))
            if (not isinstance(row, dict) or set(row) != {*binding, 'owner_id'}
                    or any(row[key] != value for key, value in binding.items())
                    or not re.fullmatch('[a-f0-9]{64}', row.get('owner_id', ''))):
                raise ValueError('已有安装档案不属于本次实例或版本。')
        else:
            _directory(destination)
            row = {**binding, 'owner_id': secrets.token_hex(32)}
            _file(profile, _json(row))
        _directory(destination)
        if capacity is not None:
            from .capacity import configured_capacity
            configured_capacity(capacity,{'managed':{'kind':'managed'}})
        private = destination / 'private'
        _directory(private, mode=0o700)
        identity = ensure_identity(private / 'identity.json', instance_id=instance_id, owner_id=row['owner_id'],
            forbidden_ids={0, 10001, postgres['uid'], postgres['gid']}, accounts=accounts)
        web = destination / 'web'
        web_owner = {'uid': identity['uid'], 'gid': identity['gid']}
        _directory(web, mode=0o700, **web_owner)
        _directory(private / 'state', mode=0o700)
        _directory(web / 'state', mode=0o700, **web_owner)
        release = destination / 'release'
        source = release / 'source'
        _directory(release)
        _directory(source)
        for item in sorted(context.bundle.release.root.rglob('*')):
            target = source / item.relative_to(context.bundle.release.root)
            if item.is_dir():
                _directory(target)
            else:
                _file(target, item.read_bytes(), mode=0o444)
        _file(release / 'release.json', context.bundle.release.document, mode=0o444)
        _file(release / 'release.sig', context.bundle.release.signature, mode=0o444)
        _file(release / 'publisher.pub', publisher_key, mode=0o444)
        verify_release(source, context.bundle.release.document, context.bundle.release.signature,
                       publisher_key, verifier=context.bundle.release.verifier)
        environment = environment_builder(context, destination / 'venv')
        if (environment.get('status') != 'ready' or environment.get('bundle_digest') != context.bundle.digest
                or environment.get('python') != str(destination / 'venv/bin/python')):
            raise ValueError('专用控制环境未准备就绪。')
        _public_environment(destination / 'venv')
        entry = ('import sys\nsys.path.insert(0, ' + repr(str(source)) + ')\n'
                 'from tools.service_deployer.control_process import main\nmain()\n').encode()
        _file(destination / 'entry.py', entry, mode=0o444)
        vault = _secret(private / 'vault.key', fernet=True)
        bootstrap = _secret(web / 'bootstrap.key', **web_owner)
        signing = _secret(web / 'signing.key', **web_owner)
        short = hashlib.sha256(instance_id.encode()).hexdigest()[:12]
        socket = '/run/siteos-cv-' + short + '/a.sock'
        agent_config = {'schema_version': 1, 'instance_id': instance_id, 'state_root': str(private / 'state'),
            'roots': {'program': str(destination), **binding['roots']}, 'vault_key_file': str(private / 'vault.key'),
            'socket_path': socket, 'allowed_uids': [identity['uid']], 'socket_gid': identity['gid'],
            'releases': [{'root': str(source), 'document': str(release / 'release.json'),
                          'signature': str(release / 'release.sig'), 'publisher_key': str(release / 'publisher.pub')}],
            'database_targets': {'managed': {'label': '本机独立 PostgreSQL', 'kind': 'managed',
                'postgres_image': postgres['image_id'], 'service_image': runtime.image_id,
                'postgres_uid': postgres['uid'], 'postgres_gid': postgres['gid'], 'service_environment': {},
                'python': '/usr/local/bin/python', 'image_contract': {
                    key: expected_runtime[key] for key in ('bundle_digest', 'recipe_digest')}}}}
        if network_policy is not None:
            agent_config['database_targets']['managed']['network_policy']=network_policy
        if capacity is not None:agent_config['capacity']=capacity
        web_config = {'schema_version': 1, 'instance_id': instance_id, 'state_root': str(web / 'state'),
            'agent_socket': socket, 'bootstrap_token_file': str(web / 'bootstrap.key'),
            'signing_key_file': str(web / 'signing.key'), 'bind_host': '127.0.0.1', 'bind_port': port,
            'allowed_hosts': ['127.0.0.1', 'localhost'], 'local_http': True}
        agent_bytes, web_bytes = _json(agent_config), _json(web_config)
        _file(private / 'agent.json', agent_bytes)
        _file(web / 'web.json', web_bytes, **web_owner)
        # Root-only seal detects changed Web-owned keys/config on reentry too.
        seal = {name: hashlib.sha256(body).hexdigest() for name, body in
                [('agent', agent_bytes), ('web', web_bytes), ('vault', vault), ('bootstrap', bootstrap), ('signing', signing)]}
        _file(private / 'seal.json', _json(seal))
        context.revalidate()
        runtime.revalidate()
        return {'status': 'prepared', 'instance_id': instance_id, 'root': str(destination),
                'agent_config': str(private / 'agent.json'), 'web_config': str(web / 'web.json'),
                'web_uid': identity['uid'], 'web_gid': identity['gid'], 'web_user': identity['name'],
                'python': environment['python'], 'entry': str(destination / 'entry.py'),
                'runtime_directory': 'siteos-cv-' + short, 'port': port, 'owner_id': row['owner_id']}
