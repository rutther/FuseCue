"""Deployment-session UI using only the bounded public control client.

The Web does not import the recovery engine or receive its vault key. Review
tokens are fetched server-side and passed to the same agent, never HTML/URLs.
"""
import time
import secrets
from django.conf import settings
from django.core import signing
from django.http import HttpResponse
from django.shortcuts import render,redirect
from django.utils.crypto import salted_hmac
from django.views.decorators.http import require_GET,require_POST
from . import web
from .state import InstallConflict
from .agent_rpc import AgentUnavailable


def _binding(request):
    instance=web._runtime.storage.target_instance
    return {'actor_digest':salted_hmac('installer-recovery-actor-v1',instance,algorithm='sha256').hexdigest(),
            'session_digest':salted_hmac('installer-recovery-session-v1',instance+':'+request.COOKIES[settings.INSTALLER_SESSION_COOKIE_NAME],algorithm='sha256').hexdigest()}


def _client():
    if not web._runtime.recovery_control or web._runtime.agent_client is None:
        raise AgentUnavailable('此代理没有开放恢复控制协议。')
    return web._runtime.agent_client


def _operation(identifier):
    row=web._runtime.store.get(str(identifier))
    if row['plan'].get('instance_id')!=web._runtime.storage.target_instance:
        raise InstallConflict('任务不属于当前部署目标。')
    return row


def _pointer(request,operation_id):
    try:
        value=signing.loads(request.COOKIES.get(settings.INSTALLER_SESSION_COOKIE_NAME+'_recovery',''),
                            salt='installer-recovery-view-v1',max_age=8*3600)
        if (value['operation_id']==operation_id and value['instance_id']==web._runtime.storage.target_instance
                and value['session_digest']==_binding(request)['session_digest']):return value['request_id']
    except (signing.BadSignature,ValueError,KeyError,TypeError):pass
    return None


def _submitted(request,row):
    response=redirect('/recovery/'+row['id']+'/')
    value={'operation_id':row['operation_id'],'instance_id':web._runtime.storage.target_instance,
           'session_digest':_binding(request)['session_digest'],'request_id':row['id']}
    response.set_cookie(settings.INSTALLER_SESSION_COOKIE_NAME+'_recovery',signing.dumps(value,salt='installer-recovery-view-v1'),
        max_age=8*3600,httponly=True,secure=getattr(settings,'INSTALLER_COOKIE_SECURE',True),samesite='Strict')
    return response


def operation_context(request,row):
    supported=False
    if row['status']=='needs_recovery' and web._runtime.recovery_control:
        supported=_client().call('recovery_capability',{'operation_id':row['id']}).get('supported') is True
    latest=_pointer(request,row['id']) if web._runtime.recovery_control else None
    return {'recovery_supported':supported,'recovery_request_key':secrets.token_hex(16),'latest_recovery':latest}


def _fields(request,allowed=()):
    if set(request.POST)-{'csrfmiddlewaretoken',*allowed} or any(len(request.POST.getlist(key))!=1 for key in request.POST):
        raise ValueError('未知或重复的恢复提交字段。')


def _request(request,identifier):
    row=_client().call('recovery_request',{'id':str(identifier),**_binding(request)})
    if row.get('id')!=str(identifier) or row.get('kind') not in ('review','confirm'):
        raise InstallConflict('恢复请求响应不匹配。')
    operation=_operation(row['operation_id'])
    return row,operation


def _submission_error(request,*,operation_id=None,request_key=None,message='部署代理暂时不可达，请查回本次请求。',code=503):
    return render(request,'installer/recovery_submission_error.html',{'error':message,
        'retry_url':request.path,'request_key':request_key,'operation_id':operation_id,'submission_unknown':code==503},status=code)


@web.guarded
@require_POST
def submit_review(request,operation_id):
    key=request.POST.get('request_key','')
    try:
        _fields(request,('request_key',));row=_operation(operation_id)
        if row['status']!='needs_recovery':raise ValueError('原任务不在中断状态。')
        client=_client()
        if client.call('recovery_capability',{'operation_id':str(operation_id)}).get('supported') is not True:
            raise ValueError('此原发行物或适配器未开放恢复。')
        submitted=client.call('recovery_review',{'operation_id':str(operation_id),'request_key':key,**_binding(request)})
        return _submitted(request,submitted)
    except AgentUnavailable:
        return _submission_error(request,operation_id=str(operation_id),request_key=key)
    except (InstallConflict,ValueError,KeyError,TypeError):
        return _submission_error(request,operation_id=str(operation_id),request_key=key,
            message='原任务状态、核对入口或请求已变化。请返回原任务查看进度；不会创建另一个安装。',code=400)


@web.guarded
@require_GET
def status(request,request_id):
    try:row,operation=_request(request,request_id)
    except InstallConflict:return HttpResponse('恢复请求不存在或不属于当前授权会话。',status=404)
    labels={'queued':'等待核对' if row['kind']=='review' else '等待确认处理','running':'正在核对原安装' if row['kind']=='review' else '正在确认恢复',
            'succeeded':'核对完成' if row['kind']=='review' else '恢复已排队','needs_recovery':'需要继续核对','failed':'本次请求未完成'}
    ticket=row['result'] if row['kind']=='review' and row['status']=='succeeded' else None
    current_review=bool(ticket and operation['status']=='needs_recovery' and ticket['epoch']==operation['epoch'])
    expired=bool(current_review and ticket['expires_at']<=time.time())
    can_confirm=current_review and not expired
    if row['kind']=='confirm' and row['status']=='succeeded' and operation['status']=='succeeded':
        labels['succeeded']='原任务已完成'
    summary=ticket.get('summary',{}) if ticket else None
    public={key:row[key] for key in ('id','kind','status','error_code')}
    return render(request,'installer/recovery.html',{'recovery':public,'operation':operation,'summary':summary,
        'status_label':labels.get(row['status'],'状态待核对'),'pending':row['status'] in ('queued','running'),
        'can_confirm':can_confirm,'expired':expired,'can_retry':row['status']=='needs_recovery' or row['error_code']=='request_expired',
        'can_review_again':operation['status']=='needs_recovery' and (expired or row['status']=='failed'),
        'review_request_key':secrets.token_hex(16)})


@web.guarded
@require_POST
def confirm(request,request_id):
    operation=None
    try:
        _fields(request);row,operation=_request(request,request_id)
        if row['kind']!='review' or row['status']!='succeeded':raise ValueError('先等待原核对结果。')
        ticket=row['result']
        key=salted_hmac('installer-recovery-confirm-v1',str(request_id)+':'+_binding(request)['session_digest'],algorithm='sha256').hexdigest()
        # Token stays between the two already-authorized control processes.
        submitted=_client().call('recovery_confirm',{'request_key':key,'review_id':ticket['id'],'token':ticket['token'],**_binding(request)})
        return _submitted(request,submitted)
    except AgentUnavailable:
        return _submission_error(request,operation_id=operation['id'] if operation else None)
    except InstallConflict:return HttpResponse('恢复核对已变化或不属于当前授权会话，请返回原任务重新核对。',status=400)
    except (ValueError,KeyError,TypeError):return HttpResponse('恢复核对结果尚未就绪或已失效。',status=400)


@web.guarded
@require_POST
def retry(request,request_id):
    try:
        _fields(request);_request(request,request_id)
        row=_client().call('recovery_retry',{'id':str(request_id),**_binding(request)})
        return _submitted(request,row)
    except InstallConflict:return HttpResponse('恢复请求不存在或不属于当前授权会话。',status=404)
    except (ValueError,KeyError,TypeError):return HttpResponse('原恢复请求已变化，请返回原任务核对。',status=400)
