"""Fenced database journal for the installer; no package code execution here.

Only a trusted executor holding the OS deployment lock may attest completed
migration/health/handoff stages. These functions are not exposed as HTTP API.
"""
import re

from django.db import transaction
from django.utils import timezone
from packaging.version import Version

from .bootstrap import HOST_API
from .dependencies import check_removal, check_site_activation, plan_install
from .models import PluginArtifact, PluginInstallation, PluginSiteState, RuntimeGeneration
from .operations import OperationConflict, _event, _locked_lease


def _current_map():
    return {row.plugin_id: row.artifact.package_sha256
            for row in PluginInstallation.objects.select_related('artifact').filter(artifact__isnull=False)}


@transaction.atomic
def plan_generation(lease, current_bundles, *, candidate=None):
    control, operation = _locked_lease(lease)
    current = {bundle.plugin_id: bundle for bundle in current_bundles}
    if len(current) != len(current_bundles) or {pid: bundle.package_sha256 for pid, bundle in current.items()} != _current_map():
        raise OperationConflict('已安装制品快照已改变，请重新核对')
    pid = operation.plugin_id
    if operation.action == 'uninstall':
        if candidate is not None:
            raise OperationConflict('卸载不能指定新制品')
        active_sites = {}
        for row in PluginSiteState.objects.filter(enabled=True).values('site_id', 'installation_id'):
            active_sites.setdefault(row['site_id'], set()).add(row['installation_id'])
        check_removal(current, pid, active_sites=active_sites)
        selected = plan_install({key: value for key, value in current.items() if key != pid}, [], host_api=HOST_API).target
    else:
        if operation.action not in ('install', 'upgrade', 'rollback') or candidate is None:
            raise OperationConflict('操作不属于代码安装生命周期')
        if candidate.plugin_id != pid or candidate.package_sha256 != operation.artifact.package_sha256:
            raise OperationConflict('候选制品与原操作不一致')
        previous = current.get(pid)
        if operation.action == 'install' and previous is not None:
            raise OperationConflict('插件已安装，应选择升级或回退')
        if operation.action != 'install' and previous is None:
            raise OperationConflict('插件尚未安装')
        if previous and ((operation.action == 'upgrade' and Version(candidate.version) <= Version(previous.version))
                         or (operation.action == 'rollback' and Version(candidate.version) >= Version(previous.version))):
            raise OperationConflict('升级或回退的版本方向不正确')
        schemas = dict(PluginInstallation.objects.filter(data_schema__gt=0).values_list('plugin_id', 'data_schema'))
        selected = plan_install(current, [candidate], host_api=HOST_API, retained_schemas=schemas).target
    artifact_map = {bundle.plugin_id: bundle.package_sha256 for bundle in selected}
    if operation.target_generation_id:
        generation = RuntimeGeneration.objects.select_for_update().get(pk=operation.target_generation_id)
        if generation.artifact_map != artifact_map or generation.status not in ('staging', 'ready'):
            raise OperationConflict('原运行代次不匹配或需要专门恢复')
        return generation, selected
    generation = RuntimeGeneration.objects.create(parent_id=control.active_generation_id, artifact_map=artifact_map)
    operation.target_generation = generation
    operation.save(update_fields=['target_generation', 'updated_at'])
    _event(operation, 'generation_allocated')
    return generation, selected


def _generation(operation):
    if operation.target_generation_id is None:
        raise OperationConflict('操作尚未分配运行代次')
    return RuntimeGeneration.objects.select_for_update().get(pk=operation.target_generation_id)


@transaction.atomic
def replace_incomplete_generation(lease):
    control, operation = _locked_lease(lease)
    previous = _generation(operation)
    if (operation.phase != 'staging' or previous.status != 'staging' or previous.manifest_sha256
            or previous.migrated_at is not None or previous.migration_plan is not None
            or previous.parent_id != control.active_generation_id):
        raise OperationConflict('已有持久副作用的代次不能按未完成暂存替换')
    previous.status = 'failed'
    previous.save(update_fields=['status'])
    generation = RuntimeGeneration.objects.create(parent_id=previous.parent_id, artifact_map=previous.artifact_map)
    operation.target_generation = generation
    operation.save(update_fields=['target_generation', 'updated_at'])
    _event(operation, 'incomplete_generation_retained')
    return generation


@transaction.atomic
def abort_preparation(lease):
    """After prior HTTP service is restored, release a pre-migration rejection."""
    control, operation = _locked_lease(lease, check_permission=False)
    generation = _generation(operation)
    if (operation.phase != 'staging' or generation.status not in ('staging', 'ready')
            or generation.migrated_at is not None or generation.health_checked_at is not None
            or generation.parent_id != control.active_generation_id):
        raise OperationConflict('已有迁移或运行切换的操作不能按预检失败退出')
    generation.status = 'failed'
    generation.save(update_fields=['status'])
    operation.status = 'failed'
    operation.error_code = 'preflight_failed'
    operation.lease_token = None
    operation.lease_expires_at = None
    operation.worker_id = ''
    operation.finished_at = timezone.now()
    operation.save(update_fields=['status', 'error_code', 'lease_token', 'lease_expires_at', 'worker_id', 'finished_at', 'updated_at'])
    control.busy_operation = None
    control.save(update_fields=['busy_operation'])
    _event(operation, 'preparation_aborted')


@transaction.atomic
def commit_site_state(lease, bundles):
    """Executor must hold OS lock and exclusive database execution fence."""
    control, operation = _locked_lease(lease)
    installed = {bundle.plugin_id: bundle for bundle in bundles}
    if (operation.phase != 'verifying' or operation.action not in ('enable', 'disable') or operation.site_id is None
            or {pid: bundle.package_sha256 for pid, bundle in installed.items()} != _current_map()
            or not type(operation.site).objects.filter(pk=operation.site_id, enabled=True).exists()):
        raise OperationConflict('站点启停的安装快照或作用域无效')
    active = set(PluginSiteState.objects.filter(site_id=operation.site_id, enabled=True).values_list('installation_id', flat=True))
    enabled = operation.action == 'enable'
    check_site_activation(installed, active, operation.plugin_id, enable=enabled)
    state, _ = PluginSiteState.objects.get_or_create(site_id=operation.site_id, installation_id=operation.plugin_id)
    if state.enabled != enabled:
        state.enabled = enabled
        state.revision += 1
        state.save(update_fields=['enabled', 'revision', 'updated_at'])
    operation.status = 'succeeded'
    operation.phase = 'committed'
    operation.lease_token = None
    operation.lease_expires_at = None
    operation.worker_id = ''
    operation.finished_at = timezone.now()
    operation.save(update_fields=['status', 'phase', 'lease_token', 'lease_expires_at', 'worker_id', 'finished_at', 'updated_at'])
    control.busy_operation = None
    control.revision += 1
    control.save(update_fields=['busy_operation', 'revision'])
    _event(operation, 'site_enabled' if enabled else 'site_disabled')


def _check_info(generation, info):
    if (generation.pk != info.number or not re.fullmatch(r'[0-9a-f]{64}', info.manifest_sha256)
            or {bundle.plugin_id: bundle.package_sha256 for bundle in info.bundles} != generation.artifact_map):
        raise OperationConflict('文件运行代次与持久操作不一致')


@transaction.atomic
def mark_generation_ready(lease, info):
    _, operation = _locked_lease(lease)
    generation = _generation(operation)
    _check_info(generation, info)
    if operation.phase != 'staging' or generation.status not in ('staging', 'ready'):
        raise OperationConflict('运行目录不在可暂存阶段')
    if generation.manifest_sha256 and generation.manifest_sha256 != info.manifest_sha256:
        raise OperationConflict('已记录的运行目录禁止替换')
    generation.manifest_sha256 = info.manifest_sha256
    generation.status = 'ready'
    generation.save(update_fields=['manifest_sha256', 'status'])
    _event(operation, 'generation_ready')


@transaction.atomic
def record_migration_success(lease):
    _, operation = _locked_lease(lease)
    generation = _generation(operation)
    if operation.phase != 'migrating' or generation.status != 'ready':
        raise OperationConflict('不能在当前阶段记录迁移成功')
    if generation.migrated_at is not None:
        return
    for pid, digest in generation.artifact_map.items():
        artifact = PluginArtifact.objects.get(plugin_id=pid, package_sha256=digest)
        installation, _ = PluginInstallation.objects.get_or_create(pk=pid)
        installation.data_schema = max(installation.data_schema, artifact.manifest['data_schema'])
        installation.save(update_fields=['data_schema', 'updated_at'])
    generation.migrated_at = timezone.now()
    generation.save(update_fields=['migrated_at'])
    _event(operation, 'migration_recorded')


@transaction.atomic
def record_health_success(lease):
    _, operation = _locked_lease(lease)
    generation = _generation(operation)
    if operation.phase != 'health' or generation.migrated_at is None or generation.status != 'ready':
        raise OperationConflict('迁移尚未记录或不在健康检查阶段')
    generation.health_checked_at = timezone.now()
    generation.save(update_fields=['health_checked_at'])
    _event(operation, 'health_recorded')


@transaction.atomic
def commit_generation(lease, info):
    control, operation = _locked_lease(lease)
    generation = _generation(operation)
    _check_info(generation, info)
    if (operation.phase != 'handoff' or generation.status != 'ready' or generation.migrated_at is None
            or generation.health_checked_at is None or generation.manifest_sha256 != info.manifest_sha256
            or generation.parent_id != control.active_generation_id):
        raise OperationConflict('运行代次尚未完成迁移、健康与受控交接')
    now = timezone.now()
    for pid, digest in generation.artifact_map.items():
        artifact = PluginArtifact.objects.get(plugin_id=pid, package_sha256=digest)
        installation, _ = PluginInstallation.objects.get_or_create(pk=pid)
        if installation.artifact_id != artifact.pk:
            installation.artifact = artifact
            installation.revision += 1
            installation.installed_at = installation.installed_at or now
            installation.save(update_fields=['artifact', 'revision', 'installed_at', 'updated_at'])
    for installation in PluginInstallation.objects.filter(artifact__isnull=False).exclude(plugin_id__in=generation.artifact_map):
        if PluginSiteState.objects.filter(installation=installation, enabled=True).exists():
            raise OperationConflict('待卸载插件仍在站点启用')
        installation.artifact = None
        installation.revision += 1
        installation.save(update_fields=['artifact', 'revision', 'updated_at'])
    if control.active_generation_id:
        RuntimeGeneration.objects.filter(pk=control.active_generation_id).update(status='retired')
    generation.status = 'active'
    generation.activated_at = now
    generation.save(update_fields=['status', 'activated_at'])
    control.active_generation = generation
    control.revision += 1
    control.save(update_fields=['active_generation', 'revision'])
    operation.phase = 'observing'
    operation.save(update_fields=['phase', 'updated_at'])
    _event(operation, 'generation_activated')


@transaction.atomic
def complete_handoff(lease, info):
    """Trusted executor calls only after observing the actual ready HTTP service."""
    control, operation = _locked_lease(lease)
    generation = _generation(operation)
    _check_info(generation, info)
    if (operation.phase != 'observing' or generation.status != 'active'
            or control.active_generation_id != generation.pk
            or generation.manifest_sha256 != info.manifest_sha256):
        raise OperationConflict('运行代次尚未进入服务观察阶段')
    control.busy_operation = None
    control.save(update_fields=['busy_operation'])
    operation.status = 'succeeded'
    operation.phase = 'committed'
    operation.lease_token = None
    operation.lease_expires_at = None
    operation.worker_id = ''
    operation.error_code = ''
    operation.finished_at = timezone.now()
    operation.save(update_fields=['status', 'phase', 'lease_token', 'lease_expires_at', 'worker_id', 'error_code', 'finished_at', 'updated_at'])
    _event(operation, 'committed')
