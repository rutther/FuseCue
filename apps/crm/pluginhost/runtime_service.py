"""Deployment-owned process control. No command or URL comes from a plugin."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .artifacts import BundleError, _object, canonical_json
from .generations import _read_regular
from .processes import stop_process_group


class RuntimeServiceFailure(RuntimeError):
    pass


def validate_probe(url):
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != 'http' or parsed.hostname != '127.0.0.1' or not parsed.port
                or parsed.username or parsed.password or parsed.path != '/healthz/' or parsed.query or parsed.fragment):
            raise ValueError
    except (ValueError, TypeError):
        raise RuntimeServiceFailure('invalid_health_endpoint') from None
    return url


@dataclass(frozen=True)
class ServiceConfig:
    argv: tuple
    cwd: Path
    socket_path: Path
    health_url: str

    @classmethod
    def load_values(cls, values):
        try:
            if set(values) != {'argv', 'cwd', 'socket', 'health_url'}:
                raise ValueError
            argv = values['argv']
            if (not isinstance(argv, list) or not 1 <= len(argv) <= 64
                    or any(not isinstance(v, str) or not v or len(v) > 4096 or '\x00' in v for v in argv)
                    or not Path(argv[0]).is_absolute() or not Path(argv[0]).is_file()):
                raise ValueError
            cwd, endpoint = Path(values['cwd']), Path(values['socket'])
            if (not cwd.is_absolute() or not cwd.is_dir() or not endpoint.is_absolute()
                    or endpoint.is_symlink() or len(os.fsencode(endpoint)) > 100):
                raise ValueError
            return cls(tuple(argv), cwd.resolve(), endpoint, validate_probe(values['health_url']))
        except (KeyError, TypeError, ValueError):
            raise RuntimeServiceFailure('invalid_service_configuration') from None

    @classmethod
    def load(cls, path):
        return cls.load_values(_object(_read_regular(Path(path), 32768), '服务配置'))


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def probe_runtime(url):
    """Never follow redirects or environment proxies, and bound the response."""
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    try:
        try:
            response = opener.open(Request(validate_probe(url), headers={'Accept': 'application/json'}), timeout=2)
        except HTTPError as error:
            response = error
        with response:
            if response.status not in (200, 503):
                raise RuntimeServiceFailure('invalid_health_response')
            body = response.read(32769)
            if len(body) > 32768:
                raise RuntimeServiceFailure('invalid_health_response')
            result = _object(body, '服务健康')
            if result.get('database') != 'ok' or not isinstance(result.get('plugins'), dict):
                raise RuntimeServiceFailure('invalid_health_response')
            return response.status, result['plugins']
    except (URLError, OSError, BundleError):
        raise RuntimeServiceFailure('service_unavailable') from None


class ControlledService:
    def __init__(self, config):
        self.config = config
        self.process = None
        self.mode = None
        self.number = None
        self.digest = None

    def stop(self):
        stop_process_group(self.process)
        self.process = None
        self.mode = None

    def start(self, *, number=None, digest=None, control_only=False):
        self.stop()
        env = dict(os.environ)
        for key in tuple(env):
            if key.startswith(('SITEOS_PLUGIN_LEASE_', 'SITEOS_PLUGIN_LOCK_', 'SITEOS_PLUGIN_OPERATION_')):
                env.pop(key)
        env.pop('SITEOS_PLUGIN_EXECUTOR_CHILD', None)
        env.pop('SITEOS_PLUGIN_CANDIDATE_GENERATION', None)
        env['SITEOS_PLUGIN_CONTROL_PLANE_ONLY'] = '1' if control_only else '0'
        env['PYTHONDONTWRITEBYTECODE'] = '1'
        if number is not None and not control_only:
            env['SITEOS_PLUGIN_CANDIDATE_GENERATION'] = str(number)
        # The wrapper execs the deployment-owned argv. Linux parent-death
        # handling prevents an orphan master if its supervisor is killed.
        if os.name == 'nt':
            # Windows loopback acceptance owns the actual dev-server process;
            # the Linux-only exec/PDEATHSIG wrapper is not a Windows supervisor.
            command = self.config.argv
            options = {'creationflags': subprocess.CREATE_NO_WINDOW}
        else:
            env['SITEOS_SERVICE_ARGV'] = json.dumps(self.config.argv)
            env['SITEOS_SERVICE_PARENT'] = str(os.getpid())
            command = [sys.executable, '-m', 'pluginhost.service_runner']
            options = {'start_new_session': True}
        self.process = subprocess.Popen(command, cwd=self.config.cwd,
                                        env=env, stdin=subprocess.DEVNULL, close_fds=True, **options)
        self.mode = 'control' if control_only else 'normal'
        self.number, self.digest = number, digest

    def observe(self, *, number, digest, ready, guard, timeout=45):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            guard()
            if self.process is None or self.process.poll() is not None:
                raise RuntimeServiceFailure('service_exited')
            try:
                status, value = probe_runtime(self.config.health_url)
                if (value.get('generation') == number and value.get('manifest_sha256') == digest
                        and value.get('mode') == 'normal' and value.get('ready') is ready
                        and status == (200 if ready else 503)):
                    return {'generation': number, 'manifest_sha256': digest, 'ready': ready}
            except RuntimeServiceFailure:
                pass
            time.sleep(.2)
        raise RuntimeServiceFailure('service_health_timeout')


class SupervisorClient:
    def __init__(self, path):
        self.path = Path(path)

    def command(self, action, lease, *, heartbeat):
        heartbeat()
        return self._request({'protocol': 1, 'action': action, 'operation': str(lease.operation_id),
                              'token': str(lease.token), 'epoch': lease.epoch}, heartbeat=heartbeat)

    def check(self):
        return self._request({'protocol': 1, 'action': 'status'}, heartbeat=lambda: None)

    def _request(self, value, *, heartbeat):
        body = canonical_json(value) + b'\n'
        if self.path.is_symlink() or not stat.S_ISSOCK(self.path.stat().st_mode):
            raise RuntimeServiceFailure('supervisor_unavailable')
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
            stream.settimeout(2)
            stream.connect(str(self.path))
            stream.sendall(body)
            result = bytearray()
            deadline = time.monotonic() + 85
            next_heartbeat = time.monotonic() + 5
            stream.settimeout(.2)
            while time.monotonic() < deadline:
                if time.monotonic() >= next_heartbeat:
                    heartbeat()
                    next_heartbeat = time.monotonic() + 5
                try:
                    chunk = stream.recv(4096)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                result.extend(chunk)
                if len(result) > 16384:
                    raise RuntimeServiceFailure('invalid_supervisor_response')
                if b'\n' in result:
                    break
            try:
                value = _object(bytes(result), '服务控制')
            except BundleError:
                raise RuntimeServiceFailure('invalid_supervisor_response') from None
            if value.get('protocol') != 1 or value.get('ok') is not True:
                raise RuntimeServiceFailure('supervisor_rejected')
            heartbeat()
            return value
