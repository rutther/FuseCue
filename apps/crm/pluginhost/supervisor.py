"""Host-only supervisor; request workers never receive its control socket API."""
import os
from pathlib import Path
import signal
import socket
import stat
import uuid

from django.conf import settings
from django.db import close_old_connections, transaction
from django.utils import timezone

from .artifacts import _object, canonical_json
from .bootstrap import HOST_API, bootstrap_runtime
from .models import PluginControl
from .operations import Lease, OperationConflict, _locked_lease
from .runtime_service import ControlledService, RuntimeServiceFailure


@transaction.atomic
def guard_command(lease, action):
    _, operation = _locked_lease(lease, check_permission=action not in ('recover', 'resume'))
    phases = {'quiesce': ('staging', 'migrating', 'health', 'handoff', 'observing'),
              'launch': ('handoff', 'observing'), 'observe': ('observing',),
              'recover': ('staging', 'migrating', 'health', 'handoff', 'observing')}
    phases['resume'] = ('staging',)
    if action not in phases or operation.phase not in phases[action] or operation.target_generation_id is None:
        raise OperationConflict('服务动作与原安装阶段不一致')
    return operation.target_generation


def _checked_snapshot(number=None):
    return bootstrap_runtime(settings.SITEOS_PLUGIN_ROOT, settings.SITEOS_PLUGIN_TRUST_ROOTS_FILE,
                             settings.BASE_DIR / 'requirements.lock', candidate=number,
                             host_api=HOST_API, source_root=settings.BASE_DIR)


class RuntimeSupervisor:
    def __init__(self, config):
        self.config = config
        self.service = ControlledService(config)
        self.stopping = False

    def dispatch(self, value):
        if value == {'protocol': 1, 'action': 'status'}:
            return {'mode': self.service.mode or 'stopped'}
        if (set(value) != {'protocol', 'action', 'operation', 'token', 'epoch'}
                or type(value['protocol']) is not int or value['protocol'] != 1
                or type(value['epoch']) is not int or value['epoch'] < 1):
            raise RuntimeServiceFailure('invalid_control_request')
        lease = Lease(uuid.UUID(value['operation']), uuid.UUID(value['token']), value['epoch'])
        action = value['action']
        target = guard_command(lease, action)
        guard = lambda: guard_command(lease, action)
        if action == 'quiesce':
            self.service.stop()
            guard()
            return {}
        if action == 'recover':
            self.service.start(control_only=True)
            return {'mode': 'control'}
        if action == 'resume':
            control = PluginControl.objects.select_related('active_generation').get(pk='deployment')
            active = control.active_generation
            snapshot = _checked_snapshot()
            number, digest = (active.pk, active.manifest_sha256) if active else (None, None)
            if ((snapshot.number if snapshot else None) != number
                    or (snapshot.manifest_sha256 if snapshot else None) != digest or target.migrated_at is not None):
                raise RuntimeServiceFailure('prior_runtime_not_safe_to_resume')
            if (self.service.process is None or self.service.process.poll() is not None
                    or self.service.mode != 'normal' or self.service.number != number or self.service.digest != digest):
                guard()
                self.service.start(number=number, digest=digest)
            return self.service.observe(number=number, digest=digest, ready=True, guard=guard)
        snapshot = _checked_snapshot(target.pk)
        if snapshot.manifest_sha256 != target.manifest_sha256:
            raise RuntimeServiceFailure('runtime_identity_mismatch')
        if action == 'launch':
            # A repeated request can observe the same running candidate. It
            # cannot restart a different operation's service after losing lease.
            if (self.service.process is None or self.service.process.poll() is not None
                    or self.service.mode != 'normal' or self.service.number != target.pk
                    or self.service.digest != target.manifest_sha256):
                guard()
                self.service.start(number=target.pk, digest=target.manifest_sha256)
        ready = action == 'observe' or target.status == 'active'
        return self.service.observe(number=target.pk, digest=target.manifest_sha256, ready=ready, guard=guard)

    def reconcile(self):
        """On stale/failed work restore the host control plane, never guess rollback."""
        close_old_connections()
        control = PluginControl.objects.select_related('busy_operation', 'active_generation').filter(pk='deployment').first()
        operation = control.busy_operation if control else None
        if operation and operation.phase not in ('queued', 'verifying', 'staging'):
            if operation.status == 'needs_recovery' or (operation.lease_expires_at and operation.lease_expires_at <= timezone.now()):
                if self.service.mode != 'control' or self.service.process.poll() is not None:
                    self.service.start(control_only=True)
            # A live installer owns the stopped/candidate service. Do not
            # automatically restart old code against a changed schema.
            return
        if self.service.process is not None and self.service.process.poll() is None:
            return
        try:
            current = _checked_snapshot()
            active = control.active_generation if control else None
            if ((current.number if current else None) != (active.pk if active else None)
                    or (current.manifest_sha256 if current else None) != (active.manifest_sha256 if active else None)):
                raise RuntimeServiceFailure('runtime_identity_mismatch')
            self.service.start(number=current.number if current else None,
                               digest=current.manifest_sha256 if current else None)
        except Exception:
            # Startup failures remain visible through the host-owned manager.
            # They never result in an installation success record.
            self.service.start(control_only=True)

    def serve(self):
        if os.name == 'nt' or not getattr(settings, 'SITEOS_PLUGIN_CONTROL_PLANE_ONLY', False):
            raise RuntimeServiceFailure('supervisor_requires_linux_host_only_process')
        import fcntl
        import ctypes
        if ctypes.CDLL(None, use_errno=True).prctl(36, 1) != 0:
            raise RuntimeServiceFailure('subreaper_unavailable')
        path = self.config.socket_path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_path = path.parent / (path.name + '.lock')
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        server = None
        identity = None
        previous_handlers = {}
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise RuntimeServiceFailure('invalid_supervisor_lock')
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if path.exists() or path.is_symlink():
                item = path.lstat()
                if not stat.S_ISSOCK(item.st_mode) or item.st_uid != os.getuid():
                    raise RuntimeServiceFailure('invalid_supervisor_socket')
                # The singleton lock proves a previous owner cannot be live.
                path.unlink()
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(str(path))
            path.chmod(0o600)
            identity = path.stat().st_ino
            server.listen(4)
            server.settimeout(.5)
            for signum in (signal.SIGTERM, signal.SIGINT):
                previous_handlers[signum] = signal.signal(signum, lambda *_: setattr(self, 'stopping', True))
            self.reconcile()
            while not self.stopping:
                try:
                    stream, _ = server.accept()
                except socket.timeout:
                    self.reconcile()
                    continue
                with stream:
                    stream.settimeout(2)
                    try:
                        data = bytearray()
                        while b'\n' not in data:
                            chunk = stream.recv(4096)
                            if not chunk or len(data) + len(chunk) > 8192:
                                raise RuntimeServiceFailure('invalid_control_request')
                            data.extend(chunk)
                        result = self.dispatch(_object(bytes(data), '服务控制'))
                        response = {'protocol': 1, 'ok': True, **result}
                    except Exception:
                        response = {'protocol': 1, 'ok': False, 'code': 'control_rejected'}
                    try:
                        stream.sendall(canonical_json(response) + b'\n')
                    except OSError:
                        pass
                close_old_connections()
        finally:
            self.service.stop()
            if server:
                server.close()
            if identity is not None and path.exists() and path.lstat().st_ino == identity:
                path.unlink()
            for signum, handler in previous_handlers.items():
                signal.signal(signum, handler)
            os.close(fd)
