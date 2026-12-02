"""Owner-scoped installation recovery over the bounded deployment protocol.

Session stores only request pointers. Private recovery tickets stay on the
authenticated server-to-agent path; no database execution in the website.
"""
import secrets
import time
from django.core import signing
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.crypto import salted_hmac
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_GET,require_POST
from django.contrib.auth.decorators import login_required
from django.db import transaction
from . import views
from .client import ControlClient,InstallationUnavailable
from .requests import _owned,_fingerprint,_no_outer_transaction

SESSION_KEY='service_install_recovery'
SALT='host-install-recovery-intent-v1'


def _url(record,request_id=None,action=None):
    name='system_service_recovery_'+(action or ('status' if request_id else 'latest'))
    values={'request_id':record.pk}
    if request_id:values['recovery_id']=request_id
    return reverse('console:'+name,kwargs=values)


def _bindings(request,record):
    key=request.session.session_key
    if not isinstance(key,str) or len(key)<16:raise ValueError('浏览器部署会话不可用。')
    scope=':'.join((str(record.actor_id),record.target_key,record.target_instance,str(record.pk)))
    return {'actor_digest':salted_hmac('host-install-recovery-actor-v1',scope,algorithm='sha256').hexdigest(),
        'session_digest':salted_hmac('host-install-recovery-session-v1',scope+':'+key,algorithm='sha256').hexdigest()}


def _intent(request,record):
    return signing.dumps({'record':str(record.pk),'session':_bindings(request,record)['session_digest'],
        'key':'host-review-'+secrets.token_hex(24)},salt=SALT)


def _read_intent(request,record):
    value=signing.loads(request.POST.get('intent',''),salt=SALT,max_age=300)
    if (value.get('record')!=str(record.pk) or value.get('session')!=_bindings(request,record)['session_digest']
            or not isinstance(value.get('key'),str)):raise ValueError('原核对页面已变化。')
    return value['key']


def _remember(request,record,*,key,kind,request_id=None,review_id=None):
    pointers=dict(request.session.get(SESSION_KEY,{}))
    pointers.pop(str(record.pk),None)
    while len(pointers)>=32:pointers.pop(next(iter(pointers)))
    pointers[str(record.pk)]={'key':key,'kind':kind,'id':request_id,'review_id':review_id,
        'binding':_bindings(request,record)['session_digest']}
    request.session[SESSION_KEY]=pointers
    # Persist the nonsecret key BEFORE sending. A lost HTTP/control response
    # must remain discoverable with GET, without enqueuing another operation.
    request.session.save()


def _pointer(request,record):
    value=request.session.get(SESSION_KEY,{}).get(str(record.pk))
    if isinstance(value,dict) and value.get('binding')==_bindings(request,record)['session_digest']:return value
    return None


def context(request,record):
    supported=False;error=''
    if record.remote_id and record.state=='needs_recovery':
        try:
            original,selected=_owned(request.user,record.pk)
            supported=ControlClient(selected).recovery_capability(str(original.remote_id)).get('supported') is True
        except ValueError:error='恢复入口暂不可用，请保留原任务并核对代理版本与连接。'
    return {'recovery_supported':supported,'recovery_intent':_intent(request,record) if supported else '',
        'latest_recovery':bool(_pointer(request,record)),'recovery_error':error}


def _current(request,request_id):
    _no_outer_transaction()
    record,selected=_owned(request.user,request_id)
    if record.remote_id is None:raise ValueError('原安装尚未被代理确认。')
    client=ControlClient(selected);remote=client.operation(str(record.remote_id))
    if (not isinstance(remote,dict) or remote.get('id')!=str(record.remote_id)
            or _fingerprint(remote.get('plan'))!=record.plan_sha256
            or remote.get('status') not in ('queued','running','needs_recovery','succeeded','failed')
            or type(remote.get('epoch')) is not int or remote['epoch']<0):
        raise InstallationUnavailable('原安装任务状态或计划不匹配。')
    return record,client,remote


def _fields(request,allowed=()):
    if set(request.POST)-{'csrfmiddlewaretoken',*allowed} or any(len(request.POST.getlist(key))!=1 for key in request.POST):
        raise ValueError('未知或重复的恢复提交字段。')


def _error(request,record=None,*,unavailable=False):
    return views._render(request,'recovery_error',{'operation':record,
        'error':'提交结果待查回。请查看原恢复请求；刷新只查询，不会另建安装。' if unavailable else
            '原任务、授权会话或核对结果已变化。请返回原安装记录重新查看，未替换原安装。'},status=503 if unavailable else 400)


@login_required
@never_cache
@require_POST
@transaction.non_atomic_requests
@sensitive_variables()
def review(request,request_id):
    record=None
    try:
        record,client,remote=_current(request,request_id);_fields(request,('intent',))
        key=_read_intent(request,record)
        if remote['status']!='needs_recovery' or client.recovery_capability(str(record.remote_id)).get('supported') is not True:
            raise ValueError('原安装不在可核对状态。')
        _remember(request,record,key=key,kind='review')
        row=client.recovery_review(key,str(record.remote_id),**_bindings(request,record))
        _remember(request,record,key=key,kind='review',request_id=row['id'])
        return redirect(_url(record,row['id']))
    except InstallationUnavailable:return _error(request,record,unavailable=True)
    except (ValueError,signing.BadSignature):return _error(request,record)


@login_required
@never_cache
@require_GET
@transaction.non_atomic_requests
@sensitive_variables()
def latest(request,request_id):
    record=None
    try:
        record,client,remote=_current(request,request_id);pointer=_pointer(request,record)
        if not pointer:raise ValueError('当前浏览器没有原请求指针。')
        row=client.recovery_request_key(pointer['key'],operation_id=str(record.remote_id),**_bindings(request,record))
        if row is not None:return redirect(_url(record,row['id']))
        # Explicit re-submit uses same signed intent/key; GET never sends work.
        intent=signing.dumps({'record':str(record.pk),'session':_bindings(request,record)['session_digest'],
            'key':pointer['key']},salt=SALT) if pointer['kind']=='review' else ''
        return views._render(request,'recovery_error',{'operation':record,'intent':intent,
            'original_review':pointer.get('review_id'),
            'error':'代理尚未查到本次请求。可以刷新查回；如需重试核对，将沿用原请求标识。'},status=200)
    except InstallationUnavailable:return _error(request,record,unavailable=True)
    except ValueError:return _error(request,record)


@login_required
@never_cache
@require_GET
@transaction.non_atomic_requests
@sensitive_variables()
def status(request,request_id,recovery_id):
    record=None
    try:
        record,client,remote=_current(request,request_id)
        row=client.recovery_request(str(recovery_id),operation_id=str(record.remote_id),**_bindings(request,record))
    except InstallationUnavailable:return _error(request,record,unavailable=True)
    except ValueError:return _error(request,record)
    ticket=row['result'] if row['kind']=='review' and row['status']=='succeeded' else None
    current=bool(ticket and remote['status']=='needs_recovery' and ticket['epoch']==remote['epoch'])
    expired=bool(current and ticket['expires_at']<=time.time())
    labels={'queued':'等待核对' if row['kind']=='review' else '等待处理恢复确认',
        'running':'正在核对原安装' if row['kind']=='review' else '正在确认恢复',
        'succeeded':'核对完成' if row['kind']=='review' else '原安装已恢复排队',
        'needs_recovery':'需要继续核对','failed':'本次请求未完成'}
    if remote['status']=='succeeded':labels['succeeded']='原安装已完成'
    values={'operation':record,'recovery':{key:row[key] for key in ('id','kind','status','error_code')},
        'status_label':labels[row['status']],'pending':row['status'] in ('queued','running'),
        'summary':ticket['summary'] if ticket else None,'expired':expired,'can_confirm':current and not expired,
        'can_retry':row['status']=='needs_recovery' or row['error_code']=='request_expired',
        'can_review_again':remote['status']=='needs_recovery' and (expired or row['status']=='failed'),
        'recovery_intent':_intent(request,record),'remote_status':views.REMOTE_LABELS[remote['status']]}
    return views._render(request,'recovery',values)


@login_required
@never_cache
@require_POST
@transaction.non_atomic_requests
@sensitive_variables()
def confirm(request,request_id,recovery_id):
    record=None
    try:
        record,client,remote=_current(request,request_id);_fields(request)
        binding=_bindings(request,record)
        key='host-confirm-'+salted_hmac('host-install-recovery-confirm-v1',
            str(recovery_id)+':'+binding['session_digest'],algorithm='sha256').hexdigest()
        _remember(request,record,key=key,kind='confirm',review_id=str(recovery_id))
        row=client.recovery_confirm(key,str(recovery_id),operation_id=str(record.remote_id),**binding)
        _remember(request,record,key=key,kind='confirm',request_id=row['id'],review_id=str(recovery_id))
        return redirect(_url(record,row['id']))
    except InstallationUnavailable:return _error(request,record,unavailable=True)
    except ValueError:return _error(request,record)


@login_required
@never_cache
@require_POST
@transaction.non_atomic_requests
@sensitive_variables()
def retry(request,request_id,recovery_id):
    record=None
    try:
        record,client,remote=_current(request,request_id);_fields(request)
        row=client.recovery_retry(str(recovery_id),operation_id=str(record.remote_id),**_bindings(request,record))
        return redirect(_url(record,row['id']))
    except InstallationUnavailable:return _error(request,record,unavailable=True)
    except ValueError:return _error(request,record)
