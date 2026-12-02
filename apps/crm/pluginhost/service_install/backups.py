"""Deployment-admin backup pages over the bounded public control protocol."""
from datetime import datetime,timezone
import secrets
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db import transaction
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.crypto import salted_hmac
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_GET,require_POST
from . import backup_client,views
from .client import InstallationUnavailable
from .requests import authorize,_no_outer_transaction
from .recovery import _fields

SALT='host-backup-intent-v1'
LABELS={'queued':'备份已排队','running':'正在备份','needs_recovery':'待核对','succeeded':'备份完成'}
RESUME_LABELS={'queued':'核对已排队','running':'正在核对原任务','succeeded':'原备份已完成',
               'failed':'本次核对未完成','needs_recovery':'本次核对待查回'}


def _current(request,target_key,*,allow_restore_reference=False):
    authorize(request.user)
    _no_outer_transaction()
    selected=views._selected(target_key)
    client=backup_client.BackupClient(selected)
    catalog=client.catalog();installed=catalog.get('completed_installation')
    installation=installed['id'] if installed is not None else None
    if installation is None and allow_restore_reference:
        from pluginhost.deployment_protocol import restore_reference
        reference=restore_reference((catalog.get('restore_control') or {}).get('reference'))
        if reference is not None:installation=reference['installation_id']
    if installation is None:raise ValueError('目标没有已确认安装或批准的还原来源。')
    key=request.session.session_key
    if not isinstance(key,str) or len(key)<16:raise ValueError('部署会话不可用。')
    scope=':'.join((str(request.user.pk),selected.key,selected.instance_id,installation))
    binding={'actor_digest':salted_hmac('host-backup-actor-v1',scope,algorithm='sha256').hexdigest(),
             'session_digest':salted_hmac('host-backup-session-v1',scope+':'+key,algorithm='sha256').hexdigest()}
    return selected,client,installation,binding


def _url(target_key,backup_id=None,resume_id=None,action=None):
    values={'target_key':target_key}
    if backup_id:values['backup_id']=backup_id
    if resume_id:values['resume_id']=resume_id
    name=action or ('resume_status' if resume_id else 'detail' if backup_id else 'history')
    return reverse('console:system_service_backup_'+name,kwargs=values)


def _intent(selected,installation,binding,backup_id=None):
    return signing.dumps({'target':selected.key,'instance':selected.instance_id,'installation':installation,
        'session':binding['session_digest'],'backup':str(backup_id) if backup_id else None,
        'key':'host-backup-'+secrets.token_hex(24)},salt=SALT)


def _read(request,selected,installation,binding,backup_id):
    token=request.POST.get('intent','')
    value=signing.loads(token,salt=SALT)
    if (not isinstance(value,dict) or value.get('target')!=selected.key or value.get('instance')!=selected.instance_id
            or value.get('installation')!=installation or value.get('session')!=binding['session_digest']
            or value.get('backup')!=(str(backup_id) if backup_id else None)
            or not isinstance(value.get('key'),str) or not value['key'].startswith('host-backup-')):
        raise ValueError('提交不属于当前目标或会话。')
    return value['key']


def _decorate(row):
    label='容量待核对' if row['status']=='needs_recovery' and row['phase']=='capacity_wait' else LABELS[row['status']]
    return {**row,'status_label':label,
        'created_label':datetime.fromtimestamp(row['created_at'],tz=timezone.utc).strftime('%Y-%m-%d %H:%M UTC'),
        'updated_label':datetime.fromtimestamp(row['updated_at'],tz=timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}


def _error(request,target_key,*,unavailable=False,intent='',backup_id=None):
    return views._render(request,'backup_error',{'page_title':'备份与恢复','target_key':target_key,
        'intent':intent,'backup_id':backup_id,'unavailable':unavailable,
        'submit_url':_url(target_key,backup_id,action='resume' if backup_id else 'create'),
        'history_url':_url(target_key)},status=503 if unavailable else 400)


@login_required
@never_cache
@require_GET
@transaction.non_atomic_requests
@sensitive_variables()
def history(request,target_key):
    try:
        selected,client,installation,binding=_current(request,target_key)
        capability=client.capability(installation)
        legacy=capability.get('reason')=='agent_upgrade_required'
        page=None if legacy else client.records(installation,cursor=request.GET.get('cursor') or None,**binding)
        if page:page={**page,'records':[_decorate(row) for row in page['records']]}
        return views._render(request,'backups',{'page_title':'备份与恢复','page_description':'查看目标实例的备份记录。',
            'target':selected,'installation_id':installation,'page':page,'legacy':legacy,
            'supported':capability['supported'],'intent':_intent(selected,installation,binding),
            'create_url':_url(target_key,action='create')})
    except InstallationUnavailable:return _error(request,target_key,unavailable=True)
    except (ValueError,TypeError,KeyError):return _error(request,target_key)


@login_required
@never_cache
@require_GET
@transaction.non_atomic_requests
@sensitive_variables()
def detail(request,target_key,backup_id,resume_id=None):
    try:
        selected,client,installation,binding=_current(request,target_key)
        row=_decorate(client.record(str(backup_id),installation,**binding))
        current=client.resume_request(str(resume_id),str(backup_id),installation,**binding) if resume_id else None
        supported=client.capability(installation)['supported']
        pending=bool(current and current['status'] in ('queued','running'))
        return views._render(request,'backup_detail',{'page_title':'备份记录','target':selected,'backup':row,
            'installation_id':installation,'resume_request':current,
            'resume_label':RESUME_LABELS[current['status']] if current else '',
            'pending':pending or row['status'] in ('queued','running'),
            'can_resume':row['status']=='needs_recovery' and supported and not pending,
            'history_url':_url(target_key),'resume_url':_url(target_key,backup_id,action='resume'),
            'intent':_intent(selected,installation,binding,backup_id)})
    except InstallationUnavailable:return _error(request,target_key,unavailable=True)
    except (ValueError,TypeError,KeyError):return _error(request,target_key)


def _submit(request,target_key,backup_id=None):
    token=request.POST.get('intent','')
    try:
        selected,client,installation,binding=_current(request,target_key)
        _fields(request,('intent','confirmed') if backup_id else ('intent',))
        key=_read(request,selected,installation,binding,backup_id)
        if backup_id:
            if request.POST.get('confirmed')!='yes':raise ValueError('请确认原任务核对。')
            old=client.resume_key(key,str(backup_id),installation,**binding)
        else:old=client.backup_key(key,installation,**binding)
        # A valid old intent may query its accepted operation after expiry.
        # Only a fresh intent can authorize a new operation.
        if old is None:
            signing.loads(token,salt=SALT,max_age=600)
            if client.capability(installation)['supported'] is not True:raise ValueError('当前不支持备份管理。')
            if backup_id:
                row=client.record(str(backup_id),installation,**binding)
                if row['status']!='needs_recovery':raise ValueError('原任务不在待核对状态。')
                old=client.resume(key,str(backup_id),installation,**binding)
            else:old=client.create(key,installation,**binding)
        return redirect(_url(target_key,backup_id,old['id']) if backup_id else _url(target_key,old['id']))
    except InstallationUnavailable:
        return _error(request,target_key,unavailable=True,intent=token,backup_id=backup_id)
    except (ValueError,TypeError,KeyError,signing.BadSignature):
        return _error(request,target_key)


@login_required
@never_cache
@require_POST
@transaction.non_atomic_requests
@sensitive_variables()
def create(request,target_key):return _submit(request,target_key)


@login_required
@never_cache
@require_POST
@transaction.non_atomic_requests
@sensitive_variables()
def resume(request,target_key,backup_id):return _submit(request,target_key,backup_id)
