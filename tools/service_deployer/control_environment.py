"""Prepare an owned installer venv from a verified offline distribution.

No global pip, website interpreter dependencies, business database, shell, or
network installs. A restart can resume only its own private recorded target.
"""
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import uuid
from .agent import AgentLease
from .control_files import checked_file, file_bytes
from .storage import _checked_directory

MARKER = '.siteos-environment.json'


def _trusted_parent(path):
    _checked_directory(path)
    if os.name == 'posix':
        for parent in (path, *path.parents):
            info = parent.stat()
            sticky = info.st_uid == 0 and info.st_mode & stat.S_ISVTX
            if info.st_uid not in (0, os.getuid()) or (info.st_mode & 0o022 and not sticky):
                raise ValueError('控制环境的上级目录不是受信部署目录。')


def _write_state(path, binding, status, error_code=''):
    temporary = path.parent / ('.environment-' + uuid.uuid4().hex)
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            json.dump({**binding, 'status': status, 'error_code': error_code}, stream, sort_keys=True, separators=(',', ':'))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _run(args, runner, timeout=60, *, json_output=False):
    try:
        result = runner(args, capture_output=True, timeout=timeout)
        if result.returncode:
            raise ValueError('独立控制环境步骤未通过，已保留恢复状态。')
        if json_output:
            if len(result.stdout) > 32768:
                raise ValueError('独立控制环境检查结果过大。')
            return json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, UnicodeError):
        raise ValueError('独立控制环境执行或检查不可用。') from None


def _tree(destination, base_python):
    _checked_directory(destination)
    for path in (destination, *destination.rglob('*')):
        info = path.lstat()
        if os.name == 'posix' and (info.st_uid not in (0, os.getuid()) or info.st_mode & 0o022):
            # Symlink mode is conventionally 0777; its target is gated below.
            if not path.is_symlink():
                raise ValueError('控制环境包含其他身份可修改的内容。')
            if info.st_uid not in (0, os.getuid()):
                raise ValueError('控制环境包含外来身份的链接。')
        if path.is_symlink():
            relative = path.relative_to(destination).as_posix()
            allowed = relative == 'lib64' and path.resolve() == destination / 'lib'
            if re.fullmatch(r'bin/python(?:3(?:\.12)?)?', relative):
                allowed = path.resolve() == base_python
            if not allowed:
                raise ValueError('控制环境包含未批准的链接。')
        elif not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)) or (path.is_file() and info.st_nlink != 1):
            raise ValueError('控制环境包含特殊文件或硬链接。')


def _probe(python, destination, expected, runner):
    script = ('import importlib.metadata as m,json,sys; names=json.loads(sys.argv[1]); '
              'print(json.dumps({"prefix":sys.prefix,"versions":{n:m.version(n) for n in names},'
              '"locations":{n:str(m.distribution(n).locate_file("")) for n in names}}))')
    result = _run([str(python), '-I', '-c', script, json.dumps(sorted(expected))], runner, json_output=True)
    if (not isinstance(result, dict) or set(result) != {'prefix', 'versions', 'locations'}
            or result['prefix'] != str(destination) or result['versions'] != expected
            or not isinstance(result['locations'], dict) or set(result['locations']) != set(expected)
            or any(not isinstance(path, str) or not Path(path).is_absolute()
                   or not Path(path).is_relative_to(destination) for path in result['locations'].values())):
        raise ValueError('控制依赖版本或位置不属于本安装环境。')
    return result


def prepare_environment(context, destination, *, python=None, runner=subprocess.run):
    context.revalidate()
    destination = Path(destination)
    _trusted_parent(destination.parent)
    python = Path(python or sys.executable).resolve()
    checked_file(python, trusted=True, limit=128 * 1024**2)
    lockfile = context.root / 'requirements.lock'
    lock = file_bytes(lockfile, trusted=True, limit=65536)
    expected = {}
    for line in lock.decode('utf-8').splitlines():
        row = re.fullmatch(r'([A-Za-z0-9_.-]+)==([^\s]+) --hash=sha256:[a-f0-9]{64}', line)
        if not row or row[1] in expected:
            raise ValueError('控制依赖锁定无效。')
        expected[row[1]] = row[2]
    if not expected or len(expected) > 128:
        raise ValueError('控制依赖锁定为空或过大。')
    binding = {'schema_version': 1, 'bundle_digest': context.bundle.digest,
               'requirements_sha256': hashlib.sha256(lock).hexdigest(),
               'python_base': str(python), 'prefix': str(destination)}
    guard = AgentLease(destination.parent) if os.name == 'posix' else nullcontext()
    with guard:
        previous = None
        if destination.exists() or destination.is_symlink():
            _checked_directory(destination)
            marker = destination / MARKER
            if not marker.is_file():
                raise ValueError('已有控制环境没有本安装归属记录，未覆盖。')
            previous = json.loads(file_bytes(marker, private=True, limit=8192))
            if (not isinstance(previous, dict) or set(previous) != {*binding, 'status', 'error_code'}
                    or any(previous[key] != value for key, value in binding.items())
                    or previous['status'] not in ('preparing', 'installing', 'checking', 'ready', 'needs_recovery')):
                raise ValueError('已有控制环境归属或版本不匹配。')
            _tree(destination, python)
        else:
            destination.mkdir(mode=0o755)
            _write_state(destination / MARKER, binding, 'preparing')
        marker = destination / MARKER
        try:
            probe = _run([str(python), '-I', '-S', '-c',
                'import json,platform,sys;print(json.dumps({"implementation":sys.implementation.name,'
                '"version":list(sys.version_info[:2]),"system":platform.system(),"machine":platform.machine()}))'],
                runner, json_output=True)
            if (not isinstance(probe, dict) or probe.get('implementation') != 'cpython' or probe.get('version') != [3, 12]
                    or probe.get('system') != 'Linux' or probe.get('machine') not in ('x86_64', 'AMD64')):
                raise ValueError('首个控制面部署目标要求Linux amd64及CPython3.12。')
            executable = destination / 'bin/python'
            if previous is None or previous['status'] != 'ready':
                _run([str(python), '-I', '-m', 'venv', str(destination)], runner, timeout=180)
                _tree(destination, python)
                _write_state(marker, binding, 'installing')
                _run([str(executable), '-I', '-m', 'pip', '--isolated', 'install', '--disable-pip-version-check',
                    '--no-index', '--only-binary=:all:', '--require-hashes', '--no-cache-dir', '--no-compile',
                    '--find-links', str(context.root / 'wheels'), '-r', str(lockfile)], runner, timeout=300)
                _tree(destination, python)
                _write_state(marker, binding, 'checking')
            _run([str(executable), '-I', '-m', 'pip', '--isolated', 'check'], runner)
            details = _probe(executable, destination, expected, runner)
            context.revalidate()
            if previous is None or previous['status'] != 'ready':
                _write_state(marker, binding, 'ready')
            return {'status': 'ready', 'python': str(executable), 'bundle_digest': context.bundle.digest,
                    'versions': details['versions']}
        except Exception:
            _write_state(marker, binding, 'needs_recovery', 'control_environment_failed')
            raise
