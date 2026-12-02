"""Verify/build runtime artifacts and start an independently owned installer.

Starting the database-free installer is not a completed business installation.
"""
import argparse
from contextlib import nullcontext
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
from .agent import AgentLease
from .control_files import checked_file, file_bytes
from .image_builder import prepare_context, recover_context, build_image
from .pg_client import CAPABILITY as PG_BACKUP_CLIENT_CAPABILITY
from .runtime_release import verify_runtime, import_runtime
from .signatures import verify_openssl
from .state import InstallStore
from .storage import _checked_directory
from .network_policy import validate_policy


def _local_docker(args, **kwargs):
    # No ambient remote context: storage checks and mutations address this host.
    if os.name != 'posix' or args[0] != 'docker':
        raise ValueError('运行镜像准备当前要求本机Linux Docker。')
    environment=kwargs.pop('env',os.environ)
    environment={key:value for key,value in environment.items()
                 if key not in {'DOCKER_CONTEXT','DOCKER_HOST','DOCKER_TLS_VERIFY','DOCKER_CERT_PATH'}}
    return subprocess.run(['docker', '--host', 'unix:///var/run/docker.sock', *args[1:]], env=environment, **kwargs)


def _capacity():
    row = _local_docker(['docker', 'info', '--format', '{{.DockerRootDir}}'], capture_output=True, timeout=15)
    if row.returncode:
        raise ValueError('本机Docker控制服务不可达。')
    path = Path(row.stdout.decode().strip())
    if not path.is_absolute() or not path.is_dir() or shutil.disk_usage(path).free < 2 * 1024**3:
        raise ValueError('本机容器存储未通过2GiB构建空间预检。')
    return {'docker_root_checked': str(path), 'free_bytes': shutil.disk_usage(path).free}


def _prepare_base(reference):
    result = _local_docker(['docker', 'image', 'inspect', reference], capture_output=True, timeout=15)
    if result.returncode:
        if not (b'no such image' in result.stderr.lower() or b'no such object' in result.stderr.lower()):
            raise ValueError('无法核对基础镜像状态。')
        result = _local_docker(['docker', 'pull', reference], capture_output=True, timeout=900)
        if result.returncode:
            raise ValueError('批准摘要的基础镜像不可用。')
        result = _local_docker(['docker', 'image', 'inspect', reference], capture_output=True, timeout=15)
    if result.returncode or len(result.stdout) > 1024**2:
        raise ValueError('基础镜像核验失败。')
    rows = json.loads(result.stdout)
    if (not isinstance(rows, list) or len(rows) != 1 or rows[0].get('Os') != 'linux'
            or rows[0].get('Architecture') != 'amd64'
            or not any(value.endswith('@' + reference.split('@')[1]) for value in rows[0].get('RepoDigests', []))):
        raise ValueError('基础镜像平台或批准摘要不匹配。')
    return rows[0]


def postgres_identity(reference):
    row = _prepare_base(reference)
    identifier = row.get('Id', '')
    if not isinstance(identifier, str) or not re.fullmatch('sha256:[a-f0-9]{64}', identifier):
        raise ValueError('数据库镜像没有有效的本机固定ID。')
    result = {'image_id': identifier}
    for field, flag in [('uid', '-u'), ('gid', '-g')]:
        probe = _local_docker(['docker', 'run', '--rm', '--network=none', '--read-only', '--cap-drop=ALL',
            '--security-opt=no-new-privileges', '--entrypoint', '/usr/bin/id', identifier, flag, 'postgres'],
            capture_output=True, timeout=30)
        if probe.returncode or not re.fullmatch(rb'[1-9][0-9]{0,9}\n?', probe.stdout):
            raise ValueError('数据库镜像的真实OS身份核验未通过。')
        value = int(probe.stdout)
        if not 0 < value < 2**31 or value == 10001:
            raise ValueError('数据库身份与业务服务隔离要求不匹配。')
        result[field] = value
    return result


def install_control(context, runtime, destination, *, instance_id, roots, port, publisher_key, network_policy=None,capacity=None):
    # Binding is checked before Docker import, account creation or unit changes.
    context.revalidate()
    runtime.revalidate()
    expected = {'bundle_digest': context.bundle.digest, 'source_digest': context.bundle.release.digest,
                'recipe_digest': context.recipe_digest, 'version': context.bundle.release.version}
    if any(getattr(runtime, key) != value for key, value in expected.items()):
        raise ValueError('源码与运行发行物不属于同一签名版本。')
    if network_policy is not None:
        network_policy=validate_policy(network_policy)
        if network_policy['port']==port:
            raise ValueError('安装器和业务端口必须不同。')
        from .docker_network import DockerNetwork
        DockerNetwork(instance_id=instance_id,owner_id='0'*64)._engine()
    import_runtime(runtime, runner=_local_docker)
    postgres = postgres_identity(context.bundle.images['postgres'])
    from .control_profile import prepare_profile
    from .control_supervisor import activate
    profile = prepare_profile(context, runtime, destination, instance_id=instance_id, roots=roots,
                              port=port, publisher_key=publisher_key, postgres=postgres,
                              **({'network_policy':network_policy} if network_policy is not None else {}),
                              **({'capacity':capacity} if capacity is not None else {}))
    result = activate(profile)
    return {**result, 'profile_root': profile['root'], 'bootstrap_token_file': str(Path(profile['root'])/'web/bootstrap.key'),
            'business_database_created': False}


def _remember(store, digest, status, *, image_id='', error_code=''):
    with store._write() as db:
        db.execute('''CREATE TABLE IF NOT EXISTS bootstrap_artifact(
            digest TEXT PRIMARY KEY, status TEXT NOT NULL, image_id TEXT NOT NULL,
            error_code TEXT NOT NULL, updated_at REAL NOT NULL)''')
        db.execute('''INSERT INTO bootstrap_artifact VALUES(?,?,?,?,?) ON CONFLICT(digest)
            DO UPDATE SET status=excluded.status,image_id=excluded.image_id,
            error_code=excluded.error_code,updated_at=excluded.updated_at''',
            (digest, status, image_id, error_code, time.time()))


def main(argv=None):
    parser = argparse.ArgumentParser(description='Verify runtime artifacts or start the independent database-free installer.')
    parser.add_argument('--action', choices=('verify', 'build', 'verify-runtime', 'import-runtime', 'install'), default='verify')
    parser.add_argument('--publisher-key', type=Path, required=True)
    parser.add_argument('--work-root', type=Path, required=True)
    parser.add_argument('--bundle', type=Path)
    parser.add_argument('--runtime-document', type=Path)
    parser.add_argument('--runtime-signature', type=Path)
    parser.add_argument('--runtime-archive', type=Path)
    parser.add_argument('--openssl', type=Path, default=Path('/usr/bin/openssl'))
    parser.add_argument('--install-root', type=Path)
    parser.add_argument('--instance-id')
    parser.add_argument('--storage-root', action='append', default=[], metavar='ID=ABSOLUTE_PATH')
    parser.add_argument('--installer-port', type=int, default=19020)
    parser.add_argument('--service-port',type=int,default=19022)
    parser.add_argument('--public-url',help='Approved HTTPS business origin; default is a private loopback SSH-tunnel origin')
    parser.add_argument('--capacity-policy',type=Path,help='Private measured host capacity policy, schema_version 1')
    args = parser.parse_args(argv)
    try:
        root = args.work_root.absolute()
        _checked_directory(root.parent)
        root.mkdir(mode=0o700, exist_ok=True)
        _checked_directory(root)
        if os.name == 'posix' and (root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077):
            raise ValueError('引导工作根必须由当前部署身份私有持有。')
        public = file_bytes(args.publisher_key.absolute(), trusted=True, limit=32)
        verifier = partial(verify_openssl, executable=args.openssl.absolute())
        store = InstallStore(root / 'control')
        lock = AgentLease(root) if os.name == 'posix' else nullcontext()
        with lock:
            if args.action in ('verify-runtime', 'import-runtime'):
                if not all((args.runtime_document, args.runtime_signature, args.runtime_archive)):
                    raise ValueError('需要完整的运行发行清单、签名和归档。')
                release = verify_runtime(args.runtime_archive.absolute(), file_bytes(args.runtime_document.absolute(), limit=8192),
                    file_bytes(args.runtime_signature.absolute(), limit=64), public, verifier=verifier)
                if args.action == 'import-runtime':
                    _capacity()
                    _remember(store, release.digest, 'importing')
                    try:
                        result = import_runtime(release, runner=_local_docker)
                    except Exception:
                        _remember(store, release.digest, 'needs_recovery', error_code='runtime_import_failed')
                        raise
                    _remember(store, release.digest, 'imported', image_id=release.image_id)
                else:
                    result = {'status': 'runtime_verified', 'image_id': release.image_id}
                print(json.dumps({**result, 'installer_panel_started': False}))
                return
            if args.bundle is None:
                raise ValueError('需要受信的源码及离线依赖发行包。')
            archive, _ = checked_file(args.bundle.absolute(), trusted=True, limit=512 * 1024**2)
            h = hashlib.sha256()
            with archive.open('rb') as source:
                for data in iter(lambda: source.read(1024**2), b''):
                    h.update(data)
            destination = root / ('source-' + h.hexdigest()[:24])
            function = recover_context if destination.exists() else prepare_context
            context = function(archive, destination, public, verifier=verifier)
            if args.action == 'verify':
                print(json.dumps({'status': 'source_verified', 'bundle_digest': context.bundle.digest,
                    'source_digest': context.bundle.release.digest, 'installer_panel_started': False}))
                return
            if args.action == 'install':
                if (not all((args.runtime_document, args.runtime_signature, args.runtime_archive,
                             args.install_root, args.instance_id)) or not args.storage_root):
                    raise ValueError('独立安装要求完整签名运行制品、安装实例及批准存储根。')
                if os.name != 'posix' or os.geteuid() != 0:
                    raise ValueError('首次系统服务安装要求本机Linux部署管理员。')
                roots = {}
                for value in args.storage_root:
                    key, separator, path = value.partition('=')
                    if not separator or key in roots or not re.fullmatch('[A-Za-z0-9_-]{1,80}', key):
                        raise ValueError('批准存储根格式无效或重复。')
                    roots[key] = Path(path)
                network_policy=validate_policy({'kind':'bridge-loopback','port':args.service_port,
                    'public_url':args.public_url or 'http://127.0.0.1:'+str(args.service_port)+'/'})
                release = verify_runtime(args.runtime_archive.absolute(), file_bytes(args.runtime_document.absolute(), limit=8192),
                    file_bytes(args.runtime_signature.absolute(), limit=64), public, verifier=verifier)
                _capacity()
                _remember(store, context.bundle.digest, 'preparing_installer')
                try:
                    capacity=None
                    if args.capacity_policy is not None:
                        from .capacity import load_capacity_policy
                        capacity=load_capacity_policy(args.capacity_policy.absolute())
                    result = install_control(context, release, args.install_root.absolute(), instance_id=args.instance_id,
                        roots=roots, port=args.installer_port, publisher_key=public,network_policy=network_policy,
                        **({'capacity':capacity} if capacity is not None else {}))
                except Exception:
                    _remember(store, context.bundle.digest, 'needs_recovery', error_code='installer_start_failed')
                    raise
                _remember(store, context.bundle.digest, 'installer_ready', image_id=release.image_id)
                print(json.dumps(result))
                return
            _capacity()
            _remember(store, context.bundle.digest, 'preparing_base')
            try:
                _prepare_base(context.bundle.images['python'])
                if PG_BACKUP_CLIENT_CAPABILITY in context.bundle.release.capabilities:
                    _prepare_base(context.bundle.images['postgres'])
                _remember(store, context.bundle.digest, 'building')
                result = build_image(context, runner=_local_docker)
            except Exception:
                _remember(store, context.bundle.digest, 'needs_recovery', error_code='runtime_build_failed')
                raise
            receipt = root / ('runtime-' + result['image_id'].split(':')[1] + '.json')
            body = json.dumps(result, sort_keys=True, separators=(',', ':'))
            if receipt.exists():
                if receipt.read_text() != body:
                    raise ValueError('已有镜像构建凭证不匹配。')
            else:
                with receipt.open('x') as output:
                    output.write(body)
                    output.flush()
                    os.fsync(output.fileno())
            _remember(store, context.bundle.digest, 'runtime_built', image_id=result['image_id'])
            print(json.dumps({'status': 'runtime_built', 'image_id': result['image_id'], 'receipt': str(receipt),
                             'installer_panel_started': False, 'business_database_created': False}))
    except Exception:
        print('Bootstrap preparation failed; inspect the protected inputs, local prerequisites and control state.', file=sys.stderr)
        raise SystemExit(1) from None
