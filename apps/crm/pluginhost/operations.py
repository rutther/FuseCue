"""Durable operation submission and fenced installer leases.

No package execution here. Installer stages must hold the current token and
epoch and must revalidate before each external effect. A lease is coordination,
not an OS sandbox or a guarantee that an expired process has actually stopped.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import hashlib
import re
import uuid

from django.core.exceptions import PermissionDenied
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from .artifacts import VerifiedBundle, canonical_json
from .models import PluginArtifact, PluginControl, PluginOperation, PluginOperationEvent, PluginRecoveryRequest

PHASES = ('queued', 'verifying', 'staging', 'migrating', 'health', 'handoff', 'observing', 'committed')
ERROR_CODES = frozenset({
    'preflight_failed', 'stale_preflight', 'artifact_unavailable', 'signature_rejected',
    'dependency_conflict', 'permission_revoked', 'staging_failed', 'migration_failed',
    'health_failed', 'handoff_failed', 'runtime_mismatch', 'worker_interrupted',
})


class OperationConflict(ValueError):
    pass


class LeaseLost(OperationConflict):
    pass


@dataclass(frozen=True)
class Lease:
    operation_id: uuid.UUID
    token: uuid.UUID
    epoch: int


def _control():
    PluginControl.objects.get_or_create(pk='deployment')
    return PluginControl.objects.select_for_update().get(pk='deployment')


def _event(operation, code):
    PluginOperationEvent.objects.create(operation=operation, epoch=operation.lease_epoch,
                                        phase=operation.phase, code=code,
                                        actor_id_snapshot=operation.recovery_actor_id or operation.actor_id)


def _authorized_actor(actor_id, *, site_action):
    actor = get_user_model().objects.filter(pk=actor_id, is_active=True, is_staff=True).first()
    if actor is None:
        return False
    permission = 'manage_site_plugins' if site_action else 'manage_deployment_plugins'
    global_operator = actor.groups.filter(name__in=getattr(settings, 'SITEOS_PLUGIN_DEPLOYMENT_OPERATOR_GROUPS', ())).exists()
    return (global_operator or (actor.has_perm('pluginhost.' + permission)
            and (not site_action or actor.has_perm('pluginhost.manage_deployment_plugins'))))


@transaction.atomic
def register_artifact(bundle):
    """Register immutable verified metadata; staging/storage is a separate step."""
    if not isinstance(bundle, VerifiedBundle):
        raise OperationConflict('只接受已验签制品')
    _control()
    existing = PluginArtifact.objects.filter(plugin_id=bundle.plugin_id, version=bundle.version).first()
    if existing:
        if existing.package_sha256 != bundle.package_sha256:
            raise OperationConflict('同版本制品禁止替换')
        return existing
    return PluginArtifact.objects.create(
        plugin_id=bundle.plugin_id, version=bundle.version, package_sha256=bundle.package_sha256,
        publisher_key_id=bundle.publisher_key_id, manifest=bundle.manifest,
        storage_key=bundle.package_sha256 + '.ncpkg',
    )


@transaction.atomic
def submit_operation(*, actor, action, plugin_id, artifact=None, site=None, expected_revision, idempotency_key):
    site_action = action in ('enable', 'disable')
    if not actor.is_authenticated or not _authorized_actor(actor.pk, site_action=site_action):
        raise PermissionDenied('没有插件管理权限')
    if action == 'recover':
        raise OperationConflict('请针对原操作使用恢复入口，不能另起并行安装')
    # Site delegation is not exposed until the existing site grant policy is
    # integrated. Global system operators can manage all sites in the meantime.
    if action not in PluginOperation.Action.values or not re.fullmatch(r'[a-z][a-z0-9]*(?:[-.][a-z0-9]+)*', plugin_id or '') or len(plugin_id) > 100:
        raise OperationConflict('插件操作或标识无效')
    if type(expected_revision) is not int or expected_revision < 0:
        raise OperationConflict('预检版本无效')
    if not isinstance(idempotency_key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', idempotency_key):
        raise OperationConflict('请求幂等键无效')
    if site_action != (site is not None):
        raise OperationConflict('部署操作与站点操作范围不一致')
    needs_artifact = action in ('install', 'upgrade', 'rollback')
    if needs_artifact != (artifact is not None) or (artifact and artifact.plugin_id != plugin_id):
        raise OperationConflict('制品与操作目标不一致')
    if site is not None and (not site.pk or not type(site).objects.filter(pk=site.pk, enabled=True).exists()):
        raise OperationConflict('站点不可用')
    control = _control()
    scope = 'site:' + str(site.pk) if site is not None else 'deployment'
    fingerprint = hashlib.sha256(canonical_json({
        'action': action, 'plugin_id': plugin_id, 'artifact': str(artifact.pk) if artifact else None,
        'scope': scope, 'revision': expected_revision, 'actor': str(actor.pk),
    })).hexdigest()
    previous = PluginOperation.objects.filter(scope=scope, idempotency_key=idempotency_key).first()
    if previous:
        if previous.request_sha256 != fingerprint:
            raise OperationConflict('幂等键已用于不同请求')
        return previous
    if expected_revision != control.revision:
        raise OperationConflict('预检已过期，请刷新后重试')
    operation = PluginOperation.objects.create(
        actor=actor, action=action, plugin_id=plugin_id, artifact=artifact, site=site,
        scope=scope, expected_revision=expected_revision, idempotency_key=idempotency_key,
        request_sha256=fingerprint,
    )
    _event(operation, 'submitted')
    return operation


def _duration(seconds):
    if type(seconds) is not int or not 30 <= seconds <= 900:
        raise OperationConflict('租约时长超出范围')
    return timedelta(seconds=seconds)


@transaction.atomic
def claim_operation(operation_id, *, worker_id, lease_seconds=180):
    if not isinstance(worker_id, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,100}', worker_id):
        raise OperationConflict('执行器标识无效')
    duration = _duration(lease_seconds)
    control = _control()
    operation = PluginOperation.objects.select_for_update().get(pk=operation_id)
    now = timezone.now()
    if control.busy_operation_id and control.busy_operation_id != operation.pk:
        return None
    if operation.status == 'running':
        if control.busy_operation_id != operation.pk or operation.lease_expires_at > now:
            return None
        # Resume the SAME operation only. The executor must reconcile durable
        # stage receipts before rerunning any effect. Epoch fences old writes.
    elif operation.status == 'queued':
        error_code = None
        if not _authorized_actor(operation.actor_id, site_action=operation.action in ('enable', 'disable')):
            error_code = 'permission_revoked'
        elif operation.expected_revision != control.revision:
            error_code = 'stale_preflight'
        if error_code:
            operation.status = 'failed'
            operation.error_code = error_code
            operation.finished_at = now
            operation.save(update_fields=['status', 'error_code', 'finished_at', 'updated_at'])
            _event(operation, error_code)
            return None
        control.revision += 1
        control.busy_operation = operation
        control.save(update_fields=['revision', 'busy_operation'])
        operation.phase = 'verifying'
    elif operation.status == 'needs_recovery':
        request = PluginRecoveryRequest.objects.select_for_update().filter(operation=operation, consumed_at__isnull=True, superseded_at__isnull=True).first()
        if (control.busy_operation_id != operation.pk or request is None
                or not _authorized_actor(request.actor_id, site_action=False)):
            return None
        operation.recovery_actor_id = request.actor_id
        operation.error_code = ''
        request.consumed_at = now
        request.save(update_fields=['consumed_at'])
    else:
        return None
    operation.status = 'running'
    operation.lease_token = uuid.uuid4()
    operation.lease_epoch += 1
    operation.worker_id = worker_id
    operation.lease_expires_at = now + duration
    operation.save(update_fields=['status', 'phase', 'lease_token', 'lease_epoch', 'worker_id', 'lease_expires_at', 'recovery_actor', 'error_code', 'updated_at'])
    _event(operation, 'lease_claimed')
    return Lease(operation.pk, operation.lease_token, operation.lease_epoch)


def _locked_lease(lease, *, check_permission=True):
    control = _control()
    operation = PluginOperation.objects.select_for_update().get(pk=lease.operation_id)
    if (control.busy_operation_id != operation.pk or operation.status != 'running'
            or operation.lease_token != lease.token or operation.lease_epoch != lease.epoch
            or operation.lease_expires_at <= timezone.now()):
        raise LeaseLost('执行租约已失效，禁止继续写入')
    if check_permission and not _authorized_actor(operation.recovery_actor_id or operation.actor_id, site_action=operation.action in ('enable', 'disable')):
        raise PermissionDenied('操作人的插件权限已撤销，停止执行并核对恢复')
    return control, operation


@transaction.atomic
def renew_lease(lease, *, lease_seconds=180):
    duration = _duration(lease_seconds)
    _, operation = _locked_lease(lease)
    operation.lease_expires_at = timezone.now() + duration
    operation.save(update_fields=['lease_expires_at', 'updated_at'])


@transaction.atomic
def record_phase(lease, phase):
    _, operation = _locked_lease(lease)
    if phase not in PHASES or PHASES.index(phase) < PHASES.index(operation.phase):
        raise OperationConflict('安装阶段无效或倒退')
    if phase != operation.phase:
        operation.phase = phase
        operation.save(update_fields=['phase', 'updated_at'])
        _event(operation, 'phase_entered')


@transaction.atomic
def fail_operation(lease, *, error_code, needs_recovery):
    control, operation = _locked_lease(lease, check_permission=False)
    if error_code not in ERROR_CODES or type(needs_recovery) is not bool:
        raise OperationConflict('失败记录必须使用已定义的安全错误码')
    if not needs_recovery and operation.phase not in ('queued', 'verifying'):
        raise OperationConflict('已进入副作用阶段，必须核对恢复后再释放部署')
    operation.status = 'needs_recovery' if needs_recovery else 'failed'
    operation.error_code = error_code
    operation.lease_token = None
    operation.lease_expires_at = None
    operation.worker_id = ''
    operation.finished_at = timezone.now() if not needs_recovery else None
    operation.save(update_fields=['status', 'error_code', 'lease_token', 'lease_expires_at', 'worker_id', 'finished_at', 'updated_at'])
    _event(operation, error_code)
    if not needs_recovery:
        control.busy_operation = None
        control.save(update_fields=['busy_operation'])


@transaction.atomic
def request_recovery(*, actor, operation_id, expected_revision, idempotency_key):
    if not actor.is_authenticated or not _authorized_actor(actor.pk, site_action=False):
        raise PermissionDenied('没有部署恢复权限')
    if type(expected_revision) is not int or expected_revision < 0 or not isinstance(idempotency_key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', idempotency_key):
        raise OperationConflict('恢复预检或幂等键无效')
    control = _control()
    operation = PluginOperation.objects.select_for_update().get(pk=operation_id)
    fingerprint = hashlib.sha256(canonical_json({'operation': str(operation.pk), 'actor': str(actor.pk), 'revision': expected_revision})).hexdigest()
    previous = PluginRecoveryRequest.objects.filter(idempotency_key=idempotency_key).first()
    if previous:
        if previous.request_sha256 != fingerprint:
            raise OperationConflict('恢复幂等键已用于不同请求')
        return previous
    if control.revision != expected_revision or control.busy_operation_id != operation.pk:
        raise OperationConflict('恢复预检已过期或原操作未占有部署')
    if operation.status != 'needs_recovery' and not (operation.status == 'running' and operation.lease_expires_at <= timezone.now()):
        raise OperationConflict('原操作仍在执行或已结束，不能请求恢复')
    pending = PluginRecoveryRequest.objects.select_for_update().filter(operation=operation, consumed_at__isnull=True, superseded_at__isnull=True).first()
    if pending:
        if _authorized_actor(pending.actor_id, site_action=False):
            raise OperationConflict('原操作已经有待处理的恢复请求')
        pending.superseded_at = timezone.now()
        pending.save(update_fields=['superseded_at'])
    request = PluginRecoveryRequest.objects.create(operation=operation, actor=actor, expected_revision=expected_revision,
                                                  idempotency_key=idempotency_key, request_sha256=fingerprint)
    operation.status = 'needs_recovery'
    operation.recovery_actor = actor
    operation.lease_token = None
    operation.lease_expires_at = None
    operation.worker_id = ''
    operation.save(update_fields=['status', 'recovery_actor', 'lease_token', 'lease_expires_at', 'worker_id', 'updated_at'])
    control.revision += 1
    control.save(update_fields=['revision'])
    _event(operation, 'recovery_requested')
    return request
