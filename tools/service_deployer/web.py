"""Actual authenticated installer panel; execution is attached separately."""
from dataclasses import asdict
from functools import wraps
import secrets

from django.conf import settings
from django.core import signing
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import path
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_POST

from .access import InstallerAccess, AccessDenied
from .state import InstallStore, InstallConflict
from .storage import StorageRegistry, StorageSnapshot, StorageError
from .coordinator import InstallCoordinator
from .process_backend import ProcessServiceBackend
from .secrets_store import DeploymentSecrets
from .postgres_backend import PostgresDatabaseBackend
from .managed_backend import ManagedServiceBackend
from .factory import coordinator_for
from .agent_proxy import RemoteStorage, RemoteCoordinator, RemoteOperations
from .agent_rpc import AgentUnavailable


class InstallerRuntime:
    def __init__(self, state_root, instance_id, roots):
        self.store = InstallStore(state_root)
        self.storage = StorageRegistry(instance_id, roots)
        self.access = InstallerAccess(self.store)
        self.coordinator = None
        self.database_targets = {}
        self.agent_client = None
        self.recovery_control=False
        self.backup_control=False
        self.restore_control=False
        self.restore_reconcile=False
        self.restore_activation=False
        self.upgrade_reviews=False
        self.upgrade_recoveries=False
        self.compensation_control=False
        self.upgrade_cleanup=False
        self.upgrade_retry=False

    def configure_execution(self, releases, key, database_targets):
        self.database_targets = dict(database_targets)
        self.coordinator = coordinator_for(self.store, self.storage, releases, key, self.database_targets)

    def connect_agent(self, client):
        catalog = client.call('catalog', {})
        if catalog['instance_id'] != self.storage.target_instance:
            raise ValueError('安装面板与部署代理实例不匹配。')
        self.storage = RemoteStorage(client, catalog)
        self.coordinator = RemoteCoordinator(client, catalog)
        self.store = RemoteOperations(client)
        self.database_targets = catalog['connections']
        self.agent_client = client
        feature=catalog.get('recovery_control',{})
        self.recovery_control=isinstance(feature,dict) and feature.get('protocol')==1 and feature.get('asynchronous') is True
        backup=catalog.get('backup_control',{})
        self.backup_control=isinstance(backup,dict) and backup.get('protocol')==1 and backup.get('asynchronous') is True
        restore=catalog.get('restore_control',{})
        self.restore_control=isinstance(restore,dict) and restore.get('protocol')==1 and restore.get('asynchronous') is True
        self.restore_reconcile=self.restore_control and 'reconcile-original' in restore.get('actions',[])
        self.restore_activation=self.restore_control and 'activate-local' in restore.get('actions',[])
        upgrade=catalog.get('application_upgrade_review_control',{})
        self.upgrade_reviews=isinstance(upgrade,dict) and upgrade.get('protocol')==1 and upgrade.get('asynchronous') is True and upgrade.get('configured') is True
        recovery=catalog.get('application_upgrade_recovery_control',{})
        self.upgrade_recoveries=isinstance(recovery,dict) and recovery.get('protocol')==1 and recovery.get('asynchronous') is True and recovery.get('configured') is True
        from .upgrade_ui_protocol import retry_available
        self.upgrade_retry=retry_available(catalog)
        from .compensation_ui_protocol import feature_available
        self.compensation_control=feature_available(catalog)
        from .upgrade_ui_protocol import cleanup_available
        self.upgrade_cleanup=cleanup_available(catalog)


_runtime = None


def bind_runtime(value):
    global _runtime
    _runtime = value


@never_cache
@require_GET
def ready(request):
    if _runtime is None or _runtime.agent_client is None:
        return JsonResponse({'status': 'unavailable'}, status=503)
    try:
        catalog = _runtime.agent_client.call('catalog', {})
        if not isinstance(catalog, dict) or catalog.get('instance_id') != _runtime.storage.target_instance:
            raise ValueError('Instance mismatch')
    except (AgentUnavailable, ValueError):
        return JsonResponse({'status': 'unavailable'}, status=503)
    return JsonResponse({'schema_version': 1, 'id': 'siteos.conversations-installer',
                         'instance_id': _runtime.storage.target_instance, 'status': 'ready'})


def guarded(view):
    @never_cache
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if _runtime is None:
            return HttpResponse('安装服务尚未配置。', status=503)
        if not _runtime.access.allowed(request.COOKIES.get(settings.INSTALLER_SESSION_COOKIE_NAME)):
            return redirect('/')
        try:
            return view(request, *args, **kwargs)
        except AgentUnavailable:
            return render(request, 'installer/error.html', {'error': '部署代理暂时不可达，安装状态没有被标记成功。请恢复控制服务后刷新。'}, status=503)
    return wrapped


@never_cache
@ensure_csrf_cookie
@require_GET
def index(request):
    if _runtime is None:
        return HttpResponse('安装服务尚未配置。', status=503)
    if _runtime.access.allowed(request.COOKIES.get(settings.INSTALLER_SESSION_COOKIE_NAME)):
        return redirect('/storage/')
    return render(request, 'installer/access.html')


@never_cache
@require_POST
@sensitive_post_parameters('access_token')
def unlock(request):
    if _runtime is None:
        return HttpResponse('安装服务尚未配置。', status=503)
    try:
        session = _runtime.access.unlock(request.POST.get('access_token', ''))
    except AccessDenied:
        return render(request, 'installer/access.html', {'error': '部署访问凭据无效、已使用或已过期，请向部署管理员核对。'}, status=403)
    response = redirect('/storage/')
    response.set_cookie(settings.INSTALLER_SESSION_COOKIE_NAME, session, max_age=8 * 3600, httponly=True,
                        secure=getattr(settings, 'INSTALLER_COOKIE_SECURE', True), samesite='Strict')
    return response


@never_cache
@require_POST
def logout(request):
    if _runtime is not None:
        from .upgrade_access import InstallerUpgradeBindings
        try:
            InstallerUpgradeBindings(_runtime.access,_runtime.agent_client).logout(
                request.COOKIES.get(settings.INSTALLER_SESSION_COOKIE_NAME))
        except (AgentUnavailable,ValueError,PermissionError):
            return render(request,'installer/error.html',{
                'error':'尚未确认后台维护授权已撤销，未完成退出。请恢复维护代理后重试。'},status=503)
    response = redirect('/')
    response.delete_cookie(settings.INSTALLER_SESSION_COOKIE_NAME, samesite='Strict')
    return response


@guarded
@require_GET
def storage(request):
    completed = _runtime.store.completed()
    if completed:
        return redirect('/operations/' + completed['id'] + '/')
    if _runtime.agent_client is not None:
        from .control_protocol import restore_reference
        catalog=_runtime.agent_client.call('catalog',{})
        reference=restore_reference((catalog.get('restore_control') or {}).get('reference'))
        if reference is not None:
            return redirect('/operations/'+reference['installation_id']+'/restores/')
    active=_runtime.store.active()
    if active:return redirect('/operations/'+active['id']+'/')
    rows = _runtime.storage.inventory()
    releases = _runtime.coordinator.releases if _runtime.coordinator else {}
    program_rows = [row for row in rows if any(release.root.is_relative_to(_runtime.storage.roots[row.target_id])
                                              for release in releases.values())]
    inventory = signing.dumps([asdict(row) for row in rows], salt='installer-storage-v1')
    return render(request, 'installer/storage.html', {'rows': rows, 'inventory_token': inventory,
            'instance_id': _runtime.storage.target_instance, 'request_key': secrets.token_hex(16),
            'execution_ready': _runtime.coordinator is not None, 'program_rows': program_rows,
            'managed_available': any(value.get('kind') == 'managed' for value in _runtime.database_targets.values()),
            'releases': [{'digest': digest, 'version': release.version} for digest, release in
                         releases.items()],
            'connections': [{'id': key, 'label': value['label'], 'automatic': value.get('kind') == 'provisioned'}
                            for key, value in _runtime.database_targets.items()]})


@guarded
@require_POST
@sensitive_post_parameters('admin_password')
def plans(request):
    try:
        rows = signing.loads(request.POST.get('inventory_token', ''), salt='installer-storage-v1', max_age=300)
        snapshots = {row['target_id']: StorageSnapshot(**row) for row in rows}
        coordinated = _runtime.coordinator is not None
        release = _runtime.coordinator.releases.get(request.POST.get('release_digest')) if coordinated else None
        if coordinated and (release is None or request.POST.get('database_connection') not in _runtime.database_targets):
            raise ValueError('发行版本或数据库连接未配置。')
        mode = (_runtime.database_targets[request.POST['database_connection']].get('kind', 'external') if coordinated else 'managed')
        names = (('program', 'database', 'media', 'temporary', 'backup') if mode == 'managed' else ('program', 'media', 'temporary', 'backup')) if coordinated else ('database', 'media', 'temporary', 'backup')
        targets = {name: request.POST.get(name + '_target', '') for name in names}
        for target in targets.values():
            if target not in snapshots:
                raise StorageError('请选择当前服务器上的有效存储目标。')
            _runtime.storage.preflight(snapshots[target], required_bytes=release.required_bytes if release else 0)
        if mode not in ('managed', 'external', 'provisioned'):
            raise ValueError('数据库部署方式无效。')
        plan = {'instance_id': _runtime.storage.target_instance, 'storage': targets, 'database_mode': mode}
        plan['storage_identity'] = {key: {field: getattr(snapshots[key],field) for field in ('device','inode','mount_id')}
                                    for key in set(targets.values())}
        if coordinated:
            if not release.root.is_relative_to(_runtime.storage.roots[targets['program']]):
                raise ValueError('发行目录不在所选程序存储范围。')
            plan.update(release_digest=release.digest, database_connection=request.POST['database_connection'])
            connection=_runtime.database_targets[request.POST['database_connection']]
            public_url=connection.get('public_url') or connection.get('network_policy',{}).get('public_url')
            if public_url:plan['public_url']=public_url
            initialization = {field: request.POST.get(name, '') for field, name in [
                ('username', 'admin_username'), ('password', 'admin_password'),
                ('workspace_name', 'workspace_name'), ('workspace_slug', 'workspace_slug')]}
            operation = _runtime.coordinator.queue(request.POST.get('request_key', ''), plan, initialization)
        else:
            operation = _runtime.store.create(request.POST.get('request_key', ''), plan)
    except AgentUnavailable:
        raise
    except (ValueError, TypeError, KeyError, signing.BadSignature):
        return render(request, 'installer/error.html', {'error': '安装计划无效或检查已过期，请重新选择并核对存储。'}, status=400)
    return redirect('/operations/' + operation['id'] + '/')


@guarded
@require_GET
def operation(request, operation_id):
    try:
        row = _runtime.store.get(str(operation_id))
        if row['plan'].get('instance_id')!=_runtime.storage.target_instance:
            raise InstallConflict('安装任务不属于当前目标。')
    except InstallConflict:
        return HttpResponse('安装操作不存在。', status=404)
    phases = {'queued': '等待执行', 'preflight': '环境与容量检查', 'provision': '准备运行环境',
              'migrate': '迁移数据库', 'initialize': '初始化管理员与工作区', 'health': '服务就绪检查'}
    from .recovery_web import operation_context
    return render(request, 'installer/operation.html', {'operation': row,**operation_context(request,row),
                   'execution_ready': _runtime.coordinator is not None, 'phase_label': phases.get(row['phase'], row['phase'])})


from . import recovery_web,backup_web,restore_web,activation_web,upgrade_web,upgrade_authority_web,compensation_web
urlpatterns = [path('', index), path('control/ready/', ready), path('unlock/', unlock), path('logout/', logout), path('storage/', storage),
               path('maintenance/upgrades/',upgrade_authority_web.panel),
               path('applications/<str:deployment_id>/upgrades/',upgrade_web.history),
               path('applications/<str:deployment_id>/upgrades/<uuid:upgrade_id>/',upgrade_web.detail),
               path('applications/<str:deployment_id>/upgrades/<uuid:upgrade_id>/review/',upgrade_web.submit),
               path('applications/<str:deployment_id>/upgrades/<uuid:upgrade_id>/retry/',upgrade_web.retry_submit),
               path('applications/<str:deployment_id>/upgrades/<uuid:upgrade_id>/cleanup/',upgrade_web.cleanup_submit),
               path('applications/<str:deployment_id>/upgrades/<uuid:upgrade_id>/compensation/',compensation_web.panel),
               path('plans/', plans), path('operations/<uuid:operation_id>/', operation),
               path('operations/<uuid:operation_id>/recovery/',recovery_web.submit_review),
               path('recovery/<uuid:request_id>/',recovery_web.status),
               path('recovery/<uuid:request_id>/confirm/',recovery_web.confirm),
               path('recovery/<uuid:request_id>/retry/',recovery_web.retry),
               path('operations/<uuid:installation_id>/backups/',backup_web.history),
               path('operations/<uuid:installation_id>/backups/create/',backup_web.create),
               path('operations/<uuid:installation_id>/backups/<uuid:backup_id>/',backup_web.detail),
               path('operations/<uuid:installation_id>/backups/<uuid:backup_id>/resume/',backup_web.resume),
               path('operations/<uuid:installation_id>/backups/<uuid:backup_id>/restore/',restore_web.prepare),
               path('operations/<uuid:installation_id>/backups/<uuid:backup_id>/restore/review/',restore_web.review),
               path('operations/<uuid:installation_id>/backups/<uuid:backup_id>/restore/create/',restore_web.create),
               path('operations/<uuid:installation_id>/restores/',restore_web.history),
               path('operations/<uuid:installation_id>/restores/<uuid:restore_id>/',restore_web.detail),
               path('operations/<uuid:installation_id>/restores/<uuid:restore_id>/reconcile/',restore_web.reconcile),
               path('operations/<uuid:installation_id>/restores/<uuid:restore_id>/activate/',activation_web.submit,{'action':'activate'}),
               path('operations/<uuid:installation_id>/restores/<uuid:restore_id>/activation-reconcile/',activation_web.submit,{'action':'activation-reconcile'}),
               path('operations/<uuid:installation_id>/restores/<uuid:restore_id>/start-local-app/',activation_web.submit,{'action':'start-local-app'}),
               path('operations/<uuid:installation_id>/backups/<uuid:backup_id>/resume/<uuid:resume_id>/',backup_web.detail)]
