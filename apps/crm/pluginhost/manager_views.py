"""Existing console UI: staged uploads and durable operations, never execution."""
from datetime import timedelta
import uuid

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from packaging.version import Version

from .artifacts import ArchiveLimits, BundleError
from .bootstrap import HOST_API, load_trust_roots
from .manager_forms import OperationForm, RecoveryForm, SiteOperationForm, UploadForm
from .models import PluginArtifact, PluginControl, PluginExecutorHeartbeat, PluginInstallation, PluginOperation, PluginSiteState
from .operations import OperationConflict, _authorized_actor, register_artifact, request_recovery, submit_operation
from .storage import BundleStore

PHASE_LABELS = dict(zip(('queued', 'verifying', 'staging', 'migrating', 'health', 'handoff', 'observing', 'committed'),
                       ('等待执行', '安装前核对', '准备运行目录', '更新数据结构', '检查插件健康', '切换运行进程', '核对实际运行', '已完成')))
ERROR_LABELS = {
    'preflight_failed': '安装前核对未通过；原运行版本已保留，可修正安装包后重新提交。',
    'stale_preflight': '当前状态已变化，请返回插件页重新核对。',
    'permission_revoked': '操作人的权限已撤销，请由有权限的管理员核对恢复。',
    'worker_interrupted': '执行器已中断，需要核对已完成步骤后继续。',
    'health_failed': '插件健康检查未通过，需要核对恢复。',
    'migration_failed': '数据迁移未完成，需要核对恢复。',
}
EVENT_LABELS = {
    'submitted': '任务已提交', 'lease_claimed': '执行器已接单', 'phase_entered': '开始此步骤',
    'generation_allocated': '已分配运行版本', 'generation_ready': '运行文件已核验',
    'migration_recorded': '数据迁移已完成', 'health_recorded': '健康检查已通过',
    'generation_activated': '运行版本已登记，等待服务核对',
    'preparation_aborted': '迁移前核对未通过，已恢复原服务并释放安装入口',
    'incomplete_generation_retained': '保留未完成目录，使用新运行版本继续',
    'migration_plan_recorded': '已记录本次迁移计划', 'migration_digests_recorded': '已封存迁移文件摘要',
    'committed': '运行版本已切换', 'recovery_requested': '恢复请求已登记',
    'site_enabled': '插件已在当前站点启用', 'site_disabled': '插件已在当前站点停用，保留数据',
}


def _authorize(request):
    if not _authorized_actor(request.user.pk, site_action=False):
        raise PermissionDenied('当前账号没有部署级插件管理权限。')


def _state():
    control = PluginControl.objects.filter(pk='deployment').first()
    heartbeat = PluginExecutorHeartbeat.objects.filter(pk='deployment').first()
    online = bool(heartbeat and timezone.now() - timedelta(seconds=90) <= heartbeat.last_seen <= timezone.now()
                  and heartbeat.mode in ('idle', 'running'))
    return {'revision': control.revision if control else 0, 'busy_operation_id': control.busy_operation_id if control else None,
            'executor_online': online, 'executor_heartbeat': heartbeat}


def _render(request, *, mode='installed', status=200, **context):
    from console.views import render_form_console, system_page_payload
    state = _state()
    state.update(mode=mode, upload_form=UploadForm(), action_key=uuid.uuid4().hex,
                 installed_count=PluginInstallation.objects.filter(artifact__isnull=False).count(),
                 artifact_count=PluginArtifact.objects.count(), operation_count=PluginOperation.objects.count(),
                 hide_toolrows=True, hide_topbar_center=True, stylesheet_version='20261103-pluginhost-2',
                 refresh_url=request.get_full_path() if request.method == 'GET' else reverse('console:system_plugins'))
    state.update(context)
    response = render_form_console(request, section_key='system_plugins',
        page_payload=system_page_payload(title='插件管理', description='安装业务能力，维护版本、依赖与运行状态。'),
        workspace_template='pluginhost/manager.html', extra_context=state,
        extra_stylesheets=['pluginhost/manager.css'], extra_scripts=['pluginhost/manager.js'])
    response.status_code = status
    return response


@login_required
@require_GET
def manager(request):
    _authorize(request)
    mode = request.GET.get('view', 'installed')
    if mode not in ('installed', 'available', 'operations'):
        mode = 'installed'
    query = request.GET.get('q', '').strip()[:200]
    if mode == 'operations':
        rows = PluginOperation.objects.select_related('artifact').order_by('-created_at')
        if query:
            rows = rows.filter(plugin_id__icontains=query)
        return _render(request, mode=mode, query=query, operations=Paginator(rows, 25).get_page(request.GET.get('page')))
    rows = PluginArtifact.objects.order_by('plugin_id', '-created_at')
    installed = {item.plugin_id: item for item in PluginInstallation.objects.select_related('artifact').filter(artifact__isnull=False)}
    if mode == 'installed':
        rows = rows.filter(pk__in=[item.artifact_id for item in installed.values()])
    if query:
        rows = rows.filter(Q(plugin_id__icontains=query) | Q(manifest__name__icontains=query))
    page = Paginator(rows, 25).get_page(request.GET.get('page'))
    site_counts = dict(PluginSiteState.objects.filter(enabled=True, installation_id__in=installed)
                       .values('installation_id').annotate(total=Count('pk')).values_list('installation_id', 'total'))
    data = []
    for artifact in page:
        installation = installed.get(artifact.plugin_id)
        data.append({'artifact': artifact, 'name': artifact.manifest.get('name', artifact.plugin_id),
                     'is_current': bool(installation and installation.artifact_id == artifact.pk),
                     'site_count': site_counts.get(artifact.plugin_id, 0) if installation else 0})
    return _render(request, mode=mode, query=query, artifacts=data, pagination=page)


@login_required
@require_POST
def upload(request):
    _authorize(request)
    form = UploadForm(request.POST, request.FILES)
    if not form.is_valid():
        return _render(request, mode='upload', upload_form=form, status=400)
    try:
        data = form.cleaned_data['package'].read(ArchiveLimits().max_archive_bytes + 1)
        roots = load_trust_roots(settings.SITEOS_PLUGIN_TRUST_ROOTS_FILE)
        # Web-owned inbox only. The executor must reverify and copy the exact
        # bytes to its own runtime store before it can create a generation.
        bundle = BundleStore(settings.SITEOS_PLUGIN_UPLOAD_ROOT).put(data, roots, host_api=HOST_API)
        artifact = register_artifact(bundle)
    except (BundleError, OperationConflict) as error:
        form.add_error(None, str(error))
        return _render(request, mode='upload', upload_form=form, status=409 if isinstance(error, OperationConflict) else 400)
    return redirect(reverse('console:system_plugin_detail', args=[artifact.plugin_id]) + '?artifact=' + str(artifact.pk))


@login_required
@require_GET
def detail(request, plugin_id):
    _authorize(request)
    versions = PluginArtifact.objects.filter(plugin_id=plugin_id).order_by('-created_at')
    selected = request.GET.get('artifact')
    try:
        artifact = get_object_or_404(versions, pk=uuid.UUID(selected)) if selected else versions.first()
    except ValueError:
        raise Http404
    if artifact is None:
        raise Http404
    installation = PluginInstallation.objects.select_related('artifact').filter(pk=plugin_id).first()
    installed = bool(installation and installation.artifact_id)
    action = 'install' if not installed else ('upgrade' if Version(artifact.version) > Version(installation.artifact.version)
                                            else 'rollback' if Version(artifact.version) < Version(installation.artifact.version) else None)
    from sitecore.models import Site
    states = {row.site_id: row for row in PluginSiteState.objects.filter(installation_id=plugin_id).select_related('site')}
    site_actions = [{'site': site, 'enabled': bool(states.get(site.pk) and states[site.pk].enabled),
                     'key': uuid.uuid4().hex} for site in Site.objects.filter(enabled=True).order_by('name', 'id')] if installed else []
    return _render(request, mode='detail', artifact=artifact, installation=installation, versions=versions,
                   planned_action=action, planned_label={'install': '安装', 'upgrade': '升级', 'rollback': '兼容回退'}.get(action),
                   site_states=states.values(), site_actions=site_actions)


@login_required
@require_POST
def site_operation_create(request):
    _authorize(request)
    form = SiteOperationForm(request.POST)
    if not form.is_valid():
        return _render(request, mode='message', status=400, error_message='站点启停参数无效，请返回插件详情重新核对。')
    state = _state()
    if not state['executor_online']:
        return _render(request, mode='message', status=503, error_message='安装执行器未连接，未创建站点操作。')
    if state['busy_operation_id']:
        return _render(request, mode='message', status=409, error_message='已有插件操作正在执行，请先查看当前操作。')
    from sitecore.models import Site
    values = form.cleaned_data
    site = get_object_or_404(Site, pk=values['site'], enabled=True)
    try:
        operation = submit_operation(actor=request.user, site=site, **{key: values[key] for key in
            ('action', 'plugin_id', 'expected_revision', 'idempotency_key')})
    except OperationConflict as error:
        return _render(request, mode='message', status=409, error_message=str(error))
    return redirect('console:system_plugin_operation', operation_id=operation.pk)


@login_required
@require_POST
def operation_create(request):
    _authorize(request)
    form = OperationForm(request.POST)
    if not form.is_valid():
        return _render(request, mode='message', status=400, error_message='操作参数不完整，请返回插件详情重新核对。')
    state = _state()
    if not state['executor_online']:
        return _render(request, mode='message', status=503, error_message='安装执行器未连接，未创建安装任务。请稍后重试。')
    if state['busy_operation_id']:
        return _render(request, mode='message', status=409, error_message='已有插件操作占用部署，请先查看当前操作。')
    values = form.cleaned_data
    artifact = get_object_or_404(PluginArtifact, pk=values['artifact']) if values['artifact'] else None
    try:
        operation = submit_operation(actor=request.user, artifact=artifact, **{key: values[key] for key in
            ('action', 'plugin_id', 'expected_revision', 'idempotency_key')})
    except OperationConflict as error:
        return _render(request, mode='message', status=409, error_message=str(error))
    return redirect('console:system_plugin_operation', operation_id=operation.pk)


@login_required
@require_GET
def operation_detail(request, operation_id):
    _authorize(request)
    operation = get_object_or_404(PluginOperation.objects.select_related('artifact'), pk=operation_id)
    phase_label = PHASE_LABELS.get(operation.phase, '核对恢复')
    error_message = ERROR_LABELS.get(operation.error_code, '操作未完成，请核对恢复记录。') if operation.error_code else ''
    if request.GET.get('format') == 'json':
        return JsonResponse({'id': str(operation.pk), 'status': operation.status, 'status_label': operation.get_status_display(),
                             'phase_label': phase_label, 'error_message': error_message})
    events = [{'record': event, 'phase_label': PHASE_LABELS.get(event.phase, '核对恢复'),
               'label': EVENT_LABELS.get(event.code, ERROR_LABELS.get(event.code, '状态已记录'))}
              for event in operation.events.all()]
    return _render(request, mode='operation', operation=operation, phase_label=phase_label, error_message=error_message,
                   events=events, status_url=reverse('console:system_plugin_operation', args=[operation.pk]) + '?format=json')


@login_required
@require_POST
def recovery(request, operation_id):
    _authorize(request)
    form = RecoveryForm(request.POST)
    if not form.is_valid():
        return _render(request, mode='message', status=400, error_message='恢复参数无效，请刷新原操作页。')
    if not _state()['executor_online']:
        return _render(request, mode='message', status=503, error_message='安装执行器未连接，未创建恢复请求。')
    try:
        request_recovery(actor=request.user, operation_id=operation_id, **form.cleaned_data)
    except PluginOperation.DoesNotExist:
        raise Http404
    except OperationConflict as error:
        return _render(request, mode='message', status=409, error_message=str(error))
    return redirect('console:system_plugin_operation', operation_id=operation_id)
