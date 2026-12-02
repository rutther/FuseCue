"""Canonical website shell over the target's existing independent installer."""
from datetime import datetime,timezone as utc_timezone
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import Http404
from django.core.exceptions import PermissionDenied
from django.db.models import Count
from django.shortcuts import redirect
from django.urls import reverse,NoReverseMatch
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters,sensitive_variables
from django.views.decorators.http import require_GET,require_http_methods
from pluginhost.models import ServiceInstallRequest
from . import approval
from .client import ControlClient,configured_targets,target
from pluginhost.service_connections.transport import Endpoint
from .forms import InstallForm
from .requests import authorize,prepare,submit,refresh

STATE_LABELS={'prepared':'等待核对','submitting':'正在提交','unknown':'提交结果待确认','accepted':'代理已受理',
              'succeeded':'安装就绪检查通过','needs_recovery':'需要核对恢复','failed':'未完成'}
REMOTE_LABELS={'queued':'等待执行','running':'执行中','succeeded':'已完成','needs_recovery':'需要核对恢复','failed':'未完成'}
PHASE_LABELS={'queued':'等待执行','preflight':'环境与容量检查','provision':'准备运行环境','migrate':'迁移独立数据库',
              'initialize':'初始化管理员与工作区','health':'服务就绪检查'}


def _render(request,template,values=None,*,status=200):
    from console.views import render_form_console,system_page_payload
    values=values or {}
    response=render_form_console(request,section_key='system_plugins',
        page_payload=system_page_payload(title=values.get('page_title','安装独立服务'),
            description=values.get('page_description','使用目标服务器的受控安装代理。')),
        workspace_template='pluginhost/service_install/'+template+'.html',
        extra_context={'hide_toolrows':True,'hide_topbar_center':True,**values},
        extra_stylesheets=['pluginhost/manager.css','pluginhost/service-install.css'])
    response.status_code=status
    return response


def _selected(key):
    try:return target(key)
    except ValueError:raise Http404 from None


def _storage_display(inventory):
    return [{**row,'sampled_datetime':datetime.fromtimestamp(row['sampled_at'],tz=utc_timezone.utc)} for row in inventory]


@login_required
@never_cache
@require_GET
@transaction.non_atomic_requests
def targets(request):
    authorize(request.user)
    rows=[]
    for selected in configured_targets():
        try:
            catalog=ControlClient(selected).catalog()
            rows.append({'target':selected,'catalog':catalog,'ready':True,'error':''})
        except ValueError:
            rows.append({'target':selected,'ready':False,'error':'安装代理暂不可达或实例/协议不匹配。'})
    return _render(request,'targets',{'targets':rows})


@login_required
@never_cache
@require_GET
@transaction.non_atomic_requests
def existing_service(request):
    """Explicit site choice only; the installed connector owns all API work."""
    authorize(request.user)
    from pluginhost.models import PluginInstallation,PluginSiteState,ServiceConnection
    from pluginhost.sdk_access import loaded_bundle,require_access
    plugin_id='siteos.conversations.connector'
    installation=PluginInstallation.objects.filter(pk=plugin_id).first()
    problem=''
    rows=[]
    if installation is None or installation.artifact_id is None:
        problem='尚未安装会话服务连接插件。请先在插件管理中安装受信的连接插件，并在需要的站点启用。'
    else:
        try:loaded_bundle(plugin_id)
        except PermissionDenied:
            problem='会话连接插件尚未加载到当前后台进程。请在插件管理中核对版本和操作记录。'
        else:
            states=PluginSiteState.objects.filter(installation_id=plugin_id,enabled=True,site__enabled=True).select_related('site').order_by('site__name','site_id')
            for state in states:
                try:
                    context=require_access(request.user,plugin_id,state.site_id,'connections.manage')
                    if 'connections.use' not in context.permissions:continue
                    urls={name:reverse('plugin_admin:'+plugin_id+':'+name,kwargs={'site_id':state.site_id})
                          for name in ('connections','create')}
                except (PermissionDenied,NoReverseMatch):continue
                rows.append({'site':context.site,'connections_url':urls['connections'],'create_url':urls['create']})
            if not rows:
                problem='当前没有可管理的已启用站点。请核对站点启用状态、已加载版本和连接管理权限。'
    if rows:
        counts=dict(ServiceConnection.objects.filter(installation_id=plugin_id,site_id__in=[row['site'].pk for row in rows])
                    .values('site_id').annotate(total=Count('pk')).values_list('site_id','total'))
        for row in rows:row['connection_count']=counts.get(row['site'].pk,0)
    return _render(request,'existing_service',{'site_choices':rows,'problem':problem,
        'page_title':'连接会话服务','page_description':'选择站点并接入已有独立服务。'})


@login_required
@never_cache
@require_http_methods(['GET','POST'])
@transaction.non_atomic_requests
@sensitive_post_parameters('admin_password')
@sensitive_variables()
def setup(request,target_key):
    authorize(request.user)
    selected=_selected(target_key)
    if request.method=='GET':
        try:
            client=ControlClient(selected)
            catalog=client.catalog()
            active=catalog.get('active_installation')
            if active:
                original=ServiceInstallRequest.objects.filter(actor_id=request.user.pk,target_key=selected.key,
                    target_instance=selected.instance_id,remote_id=active['id']).first()
                if original:return redirect(reverse('console:system_service_install_request',kwargs={'request_id':original.pk}))
                return _render(request,'error',{'error':'目标实例已有安装任务。请由原操作人查看原记录，不能重新初始化。'},status=409)
            from pluginhost.deployment_protocol import restore_reference
            reference=restore_reference((catalog.get('restore_control') or {}).get('reference'))
            if reference is not None:
                return redirect(reverse('console:system_service_restore_history',kwargs={'target_key':selected.key}))
            inventory=client.inventory()
            token=('' if catalog.get('completed_installation') else
                approval.issue(request.user,session_key=request.session.session_key,
                    selected=selected,catalog=catalog,inventory=inventory))
        except ValueError:
            return _render(request,'error',{'error':'目标安装代理未就绪或返回的实例不匹配，请核对部署配置。'},status=503)
    else:
        token=request.POST.get('approval','')
        try:
            approved=approval.read(token,actor=request.user,session_key=request.session.session_key,selected=selected)
            catalog,inventory=approved['catalog'],approved['inventory']
        except ValueError:
            return _render(request,'error',{'error':'安装页面已过期或不属于当前浏览器、操作人和目标，请返回重新核对。'},status=400)
    if catalog.get('completed_installation'):
        plan=catalog['completed_installation']['plan']
        version=next((row['version'] for row in catalog['releases'] if row['digest']==plan['release_digest']),
                     '当前发行目录无法确认原安装版本')
        labels={'program':'程序配置','database':'数据库数据','media':'私有附件','temporary':'临时文件','backup':'备份'}
        locations=[{'label':labels[name],'path':catalog['roots'][key]} for name,key in plan['storage'].items()]
        from . import upgrades
        origin=catalog['completed_installation'].get('application_origin') or {}
        upgrade_url=(upgrades.entry_url(selected,plan['instance_id']) if origin.get('status')=='verified' else '')
        current=None
        if origin.get('status')=='verified':
            try:current=upgrades.current_summary(request,selected.key,plan['instance_id'])
            except (ValueError,KeyError,TypeError):pass
        return _render(request,'installed',{'target':selected,'catalog':catalog,'installed_version':version,
            'upgrade_url':upgrade_url,'current_publication':current,
            'page_title':'独立服务维护','page_description':'核对当前发布版本，查看维护与安装历史。',
            'installed_locations':locations,'inventory':_storage_display(inventory)})
    form=InstallForm(request.POST if request.method=='POST' else None,catalog=catalog,inventory=inventory)
    if request.method=='POST' and form.is_valid():
        try:
            plan,initialization=form.installation()
            record=prepare(request.user,identity=approved['identity'],target_key=selected.key,plan=plan)
            record=submit(request.user,record.pk,initialization)
            return redirect(reverse('console:system_service_install_request',kwargs={'request_id':record.pk}))
        except ValueError:
            form.add_error(None,'安装计划未提交，请核对当前目标、目录和原请求记录。')
    visible=_storage_display(inventory)
    return _render(request,'setup',{'target':selected,'catalog':catalog,'inventory':visible,'form':form,'approval':token},
                   status=400 if request.method=='POST' else 200)


@login_required
@never_cache
@require_GET
@transaction.non_atomic_requests
def operation(request,request_id):
    authorize(request.user)
    record=ServiceInstallRequest.objects.filter(pk=request_id,actor_id=request.user.pk).first()
    if record is None:raise Http404
    error=''
    try:record=refresh(request.user,record.pk)
    except ValueError:error='当前无法读取代理的最新状态。保留原请求，请恢复连接后刷新；不会自动另建安装任务。'
    service_url=''
    if record.state=='succeeded' and record.plan.get('public_url'):
        try:service_url=Endpoint(record.plan['public_url'],allow_loopback_http=True).origin+'/'
        except ValueError:pass
    from .recovery import context
    recovery=context(request,record) if not error else {}
    return _render(request,'operation',{'operation':record,'error':error,'service_url':service_url,**recovery,
        'state_label':STATE_LABELS.get(record.state,'状态待核对'),
        'remote_label':REMOTE_LABELS.get(record.remote_status,'尚待确认'),
        'phase_label':PHASE_LABELS.get(record.remote_phase,'尚待确认')})
