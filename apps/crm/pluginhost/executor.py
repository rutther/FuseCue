"""Real durable installer: verified files -> fresh Django -> supervised service."""
import os
import platform
import sys

from django.conf import settings
from django.db import close_old_connections
from django.utils import timezone

from .artifacts import ArchiveLimits, BundleError
from .bootstrap import HOST_API, host_environment, load_trust_roots
from .child_process import run_child
from .generations import GenerationStore, InstallerBusy
from .lifecycle import (plan_generation, replace_incomplete_generation, abort_preparation, commit_site_state, mark_generation_ready,
                        record_migration_success, record_health_success, commit_generation, complete_handoff)
from .migration_protocol import store_migration_plan
from .models import PluginControl, PluginExecutorHeartbeat, PluginOperation, RuntimeGeneration
from .operations import claim_operation, renew_lease, record_phase, fail_operation
from .runtime_service import SupervisorClient
from .storage import BundleStore


class PluginExecutor:
    def __init__(self, *, worker_id, socket_path, cancelled=lambda: False):
        self.worker_id = worker_id
        self.client = SupervisorClient(socket_path)
        self.cancelled = cancelled
        self.store = GenerationStore(settings.SITEOS_PLUGIN_ROOT)
        self.inbox = BundleStore(settings.SITEOS_PLUGIN_UPLOAD_ROOT)

    def heartbeat(self, lease=None):
        if self.cancelled():
            raise InterruptedError('installer_stopping')
        if lease is not None:
            renew_lease(lease)
        PluginExecutorHeartbeat.objects.update_or_create(pk='deployment', defaults={
            'worker_id': self.worker_id, 'last_seen': timezone.now(),
            'mode': 'running' if lease else 'idle', 'operation_id': lease.operation_id if lease else None})

    def policy(self):
        versions, imports = host_environment(settings.BASE_DIR / 'requirements.lock', source_root=settings.BASE_DIR)
        return dict(trust_roots=load_trust_roots(settings.SITEOS_PLUGIN_TRUST_ROOTS_FILE), host_api=HOST_API,
                    host_versions=versions, host_imports=imports, python_version=platform.python_version())

    def candidate_step(self, lease, info, step, lock):
        env = {**os.environ, 'SITEOS_PLUGIN_CONTROL_PLANE_ONLY': '0', 'SITEOS_PLUGIN_EXECUTOR_CHILD': '1',
               'SITEOS_PLUGIN_CANDIDATE_GENERATION': str(info.number),
               'SITEOS_PLUGIN_OPERATION_ID': str(lease.operation_id), 'SITEOS_PLUGIN_LEASE_TOKEN': str(lease.token),
               'SITEOS_PLUGIN_LEASE_EPOCH': str(lease.epoch)}
        result = run_child([sys.executable, str(settings.BASE_DIR / 'manage.py'), 'plugin_candidate',
                            '--generation', str(info.number), '--step', step], cwd=settings.BASE_DIR,
                           env=env, heartbeat=lambda: self.heartbeat(lease), held_lock=lock)
        if result.get('generation') != info.number or result.get('step') != step:
            raise BundleError('候选子进程响应身份不一致')
        return result

    def _service(self, action, lease):
        return self.client.command(action, lease, heartbeat=lambda: self.heartbeat(lease))

    def _execute(self, lease, lock):
        policy = self.policy()  # Recheck actual host lock and publisher revocation per operation.
        operation = PluginOperation.objects.select_related('artifact').get(pk=lease.operation_id)
        if operation.action in ('enable', 'disable'):
            from .candidate_steps import schema_lock
            current = self.store.current(**policy)
            with schema_lock():
                self.heartbeat(lease)
                commit_site_state(lease, current.bundles if current else ())
            return
        if operation.phase == 'verifying':
            current = self.store.current(**policy)
            candidate = None
            if operation.artifact_id:
                data = self.inbox._read(operation.artifact.package_sha256, ArchiveLimits())
                candidate = self.store.bundles.put(data, policy['trust_roots'], host_api=HOST_API)
            generation, selected = plan_generation(lease, current.bundles if current else (), candidate=candidate)
            record_phase(lease, 'staging')
        else:
            generation = RuntimeGeneration.objects.get(pk=operation.target_generation_id)
            selected = tuple(self.store.bundles.load(digest, policy['trust_roots'], host_api=HOST_API)
                             for digest in generation.artifact_map.values())
        operation.refresh_from_db()
        if operation.phase == 'staging':
            directory = self.store._directory(generation.pk)
            if directory.exists():
                try:
                    info = self.store.load(generation.pk, **policy)
                except BundleError:
                    # Keep all incomplete files for diagnosis. Only a generation
                    # with no frozen/migrated facts may be replaced by a new ID.
                    generation = replace_incomplete_generation(lease)
                    info = self.store.prepare(lock, generation.pk, selected, **policy)
            else:
                info = self.store.prepare(lock, generation.pk, selected, **policy)
            mark_generation_ready(lease, info)
            plan = self.candidate_step(lease, info, 'plan', lock)
            store_migration_plan(lease, plan['inventory'])
            self._service('quiesce', lease)
            record_phase(lease, 'migrating')
        else:
            info = self.store.load(generation.pk, **policy)
            if (info.manifest_sha256 != generation.manifest_sha256
                    or {b.plugin_id: b.package_sha256 for b in info.bundles} != generation.artifact_map):
                raise BundleError('恢复的代次文件不匹配')
        operation.refresh_from_db()
        if operation.phase == 'migrating':
            self._service('quiesce', lease)
            self.candidate_step(lease, info, 'migrate', lock)
            record_migration_success(lease)
            record_phase(lease, 'health')
        operation.refresh_from_db()
        if operation.phase == 'health':
            self._service('quiesce', lease)
            self.candidate_step(lease, info, 'health', lock)
            record_health_success(lease)
            record_phase(lease, 'handoff')
        operation.refresh_from_db()
        if operation.phase == 'handoff':
            current = self.store.current(**policy)
            if current is None or current.number != info.number:
                self.heartbeat(lease)
                self.store.publish(lock, info, expected_current=generation.parent_id, **policy)
            self._service('launch', lease)
            commit_generation(lease, info)
        operation.refresh_from_db()
        if operation.phase == 'observing':
            current = self.store.current(**policy)
            if current is None or current.number != info.number or current.manifest_sha256 != info.manifest_sha256:
                raise BundleError('服务观察时运行指针不一致')
            self._service('launch', lease)
            self._service('observe', lease)
            complete_handoff(lease, info)
        else:
            raise BundleError('安装操作未进入可完成的服务观察阶段')

    def run_once(self):
        close_old_connections()
        try:
            with self.store.exclusive() as lock:
                self.client.check()  # Real supervisor round trip, never a fabricated online row.
                self.heartbeat()
                control = PluginControl.objects.filter(pk='deployment').first()
                operation = (PluginOperation.objects.filter(pk=control.busy_operation_id).first()
                             if control and control.busy_operation_id else
                             PluginOperation.objects.filter(status='queued').order_by('created_at', 'id').first())
                if operation is None:
                    return False
                lease = claim_operation(operation.pk, worker_id=self.worker_id)
                if lease is None:
                    return False
                try:
                    self.heartbeat(lease)
                    self._execute(lease, lock)
                except Exception:
                    operation.refresh_from_db()
                    if operation.phase == 'staging':
                        try:
                            self.client.command('resume', lease, heartbeat=lambda: None)
                            abort_preparation(lease)
                            return True
                        except Exception:
                            pass
                    phases = {'verifying': 'preflight_failed', 'staging': 'staging_failed', 'migrating': 'migration_failed',
                              'health': 'health_failed', 'handoff': 'handoff_failed', 'observing': 'handoff_failed'}
                    if operation.phase not in ('queued', 'verifying'):
                        try:
                            self.client.command('recover', lease, heartbeat=lambda: None)
                        except Exception:
                            pass  # Supervisor watchdog independently restores control on lease expiry.
                    try:
                        fail_operation(lease, error_code=phases.get(operation.phase, 'worker_interrupted'),
                                       needs_recovery=operation.phase not in ('queued', 'verifying'))
                    except Exception:
                        pass  # Lost leases cannot write a newer attempt's result.
                return True
        except InstallerBusy:
            return False
