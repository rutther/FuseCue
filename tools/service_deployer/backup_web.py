"""PC maintenance UI over bounded public RPC; no vault, PG or Docker access."""
from datetime import datetime,timezone
import secrets
from django.http import HttpResponse
from django.shortcuts import render,redirect
from django.views.decorators.http import require_GET,require_POST
from . import web
from .agent_rpc import AgentUnavailable
from .state import InstallConflict
from .recovery_web import _binding,_fields,_operation


LABELS={'queued':'备份已排队','running':'正在备份','needs_recovery':'待核对','succeeded':'备份完成'}


def _base(operation):return '/operations/'+operation['id']+'/backups/'


def _client():
    if not web._runtime.backup_control or web._runtime.agent_client is None:
        raise AgentUnavailable('当前运行版本未开放备份管理。')
    return web._runtime.agent_client


def _decorate(row):
    label='容量待核对' if row['status']=='needs_recovery' and row['phase']=='capacity_wait' else LABELS.get(row['status'],'状态待核对')
    return {**row,'status_label':label,
        'created_label':datetime.fromtimestamp(row['created_at'],tz=timezone.utc).strftime('%Y-%m-%d %H:%M UTC'),
        'updated_label':datetime.fromtimestamp(row['updated_at'],tz=timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}


def _record(request,operation,identity):
    value=_client().call('backup_record',{'installation_id':operation['id'],'id':str(identity),**_binding(request)})
    if value.get('id')!=str(identity) or value.get('installation_id')!=operation['id']:
        raise InstallConflict('备份响应与当前安装不匹配。')
    return _decorate(value)


def _submission_error(request,operation,key,*,resume=False,invalid=False):
    return render(request,'installer/backup_submission_error.html',{'operation':operation,'base_url':_base(operation),
        'request_key':key,'resume_action':resume,'invalid':invalid},status=400 if invalid else 503)


@web.guarded
@require_GET
def history(request,installation_id):
    try:operation=_operation(str(installation_id))
    except InstallConflict:return HttpResponse('安装记录不存在或不属于当前服务器。',status=404)
    supported=False;page=None
    if web._runtime.backup_control:
        client=_client()
        try:
            page=client.call('backup_records',{'installation_id':operation['id'],
                'cursor':request.GET.get('cursor') or None,**_binding(request)})
            page={**page,'records':[_decorate(row) for row in page['records']]}
            supported=client.call('backup_capability',{'installation_id':operation['id']}).get('supported') is True
        except (InstallConflict,ValueError):return HttpResponse('备份记录或分页范围已变化，请返回安装记录重新进入。',status=404)
    return render(request,'installer/backups.html',{'operation':operation,'page':page,'base_url':_base(operation),
        'supported':supported,'request_key':secrets.token_hex(16),'control_available':web._runtime.backup_control})


@web.guarded
@require_POST
def create(request,installation_id):
    key=request.POST.get('request_key','');operation=None
    try:
        _fields(request,('request_key',));operation=_operation(str(installation_id));client=_client()
        old=client.call('backup_request_key',{'request_key':key,**_binding(request)})
        if old is not None:
            if old.get('installation_id')!=operation['id']:raise InstallConflict('请求属于不同安装。')
            return redirect(_base(operation)+old['id']+'/')
        if client.call('backup_capability',{'installation_id':operation['id']}).get('supported') is not True:
            raise ValueError('备份策略或适配器尚未配置。')
        row=client.call('backup_create',{'installation_id':operation['id'],'request_key':key,**_binding(request)})
        if row.get('installation_id')!=operation['id']:raise InstallConflict('备份目标不匹配。')
        return redirect(_base(operation)+row['id']+'/')
    except AgentUnavailable:
        if operation is None:return HttpResponse('部署代理暂时不可达，请返回原安装。',status=503)
        return _submission_error(request,operation,key)
    except (InstallConflict,ValueError,TypeError,KeyError):
        if operation is None:return HttpResponse('安装或提交范围无效。',status=400)
        return _submission_error(request,operation,key,invalid=True)


@web.guarded
@require_GET
def detail(request,installation_id,backup_id,resume_id=None):
    try:
        operation=_operation(str(installation_id));row=_record(request,operation,backup_id)
        current=None
        if resume_id is not None:
            current=_client().call('backup_resume_request',{'id':str(resume_id),**_binding(request)})
            if current.get('backup_id')!=row['id']:raise InstallConflict('核对请求属于另一备份。')
        pending=row['status'] in ('queued','running') or bool(current and current['status'] in ('queued','running'))
        supported=_client().call('backup_capability',{'installation_id':operation['id']}).get('supported') is True
        title='已提交核对' if current and current['status'] in ('queued','running') else row['status_label']
        return render(request,'installer/backup_detail.html',{'operation':operation,'backup':row,'base_url':_base(operation),
            'resume_request':current,'pending':pending,'title':title,'supported':supported,'request_key':secrets.token_hex(16),
            'restore_available':web._runtime.restore_control})
    except (InstallConflict,ValueError,TypeError,KeyError):return HttpResponse('备份或核对记录不存在、范围已变化或不属于当前维护会话。',status=404)


@web.guarded
@require_POST
def resume(request,installation_id,backup_id):
    key=request.POST.get('request_key','');operation=None
    try:
        _fields(request,('request_key','confirmed'));operation=_operation(str(installation_id))
        if request.POST.get('confirmed')!='yes':raise ValueError('请明确确认核对原任务。')
        row=_record(request,operation,backup_id);client=_client()
        old=client.call('backup_resume_key',{'request_key':key,**_binding(request)})
        if old is not None:
            if old.get('backup_id')!=row['id']:raise InstallConflict('继续请求属于另一备份。')
            return redirect(_base(operation)+row['id']+'/resume/'+old['id']+'/')
        if row['status']!='needs_recovery':raise ValueError('原备份不在待核对状态。')
        submitted=client.call('backup_resume_created',{'id':row['id'],'request_key':key,
            'confirmation':'RESUME UNSTARTED BACKUP',**_binding(request)})
        if submitted.get('backup_id')!=row['id']:raise InstallConflict('继续请求目标不同。')
        return redirect(_base(operation)+row['id']+'/resume/'+submitted['id']+'/')
    except AgentUnavailable:
        if operation is None:return HttpResponse('部署代理暂时不可达。',status=503)
        return _submission_error(request,operation,key,resume=True)
    except (InstallConflict,ValueError,TypeError,KeyError):
        if operation is None:return HttpResponse('原备份提交范围无效。',status=400)
        return _submission_error(request,operation,key,resume=True,invalid=True)
