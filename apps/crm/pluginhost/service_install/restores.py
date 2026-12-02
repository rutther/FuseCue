"""Deployment-admin restore pages using the same public agent as standalone UI."""
import secrets
import time
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db import transaction
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_GET,require_POST
from . import backups,restore_client,views
from .client import InstallationUnavailable
from .recovery import _fields

SALT='host-restore-intent-v1'
FOLLOWUP_SALT='host-restore-followup-v1'
LABELS={'queued':'还原已排队','running':'正在还原','needs_recovery':'原任务待核对','awaiting_activation':'数据已还原，等待启用',
        'awaiting_cutover':'本地已启用，等待业务切换'}
FOLLOWUP_LABELS={'queued':'核对已排队','running':'正在核对原任务','succeeded':'原任务核对完成',
                 'failed':'本次核对未完成','needs_recovery':'本次核对需要查回'}


def _current(request,target_key):
    selected,backup_client,installation,binding=backups._current(request,target_key,allow_restore_reference=True)
    return selected,backup_client,restore_client.RestoreClient(selected),installation,binding


def _reference_mode(client):
    catalog=client.catalog()
    feature=catalog.get('restore_control') or {}
    return isinstance(feature,dict) and isinstance(feature.get('reference'),dict)


def _url(target_key,action='history',backup_id=None,restore_id=None):
    values={'target_key':target_key}
    if backup_id:values['backup_id']=backup_id
    if restore_id:values['restore_id']=restore_id
    return reverse('console:system_service_restore_'+action,kwargs=values)


def _error(request,target_key,*,unavailable=False,intent='',backup_id=None):
    return views._render(request,'restore_error',{'page_title':'还原管理','target_key':target_key,
        'unavailable':unavailable,'intent':intent,'history_url':_url(target_key),
        'submit_url':_url(target_key,'create',backup_id=backup_id) if backup_id else ''},status=503 if unavailable else 400)


def _source(backups_client,backup_id,installation,binding):
    row=backups_client.record(str(backup_id),installation,**binding)
    if row['status']!='succeeded':raise ValueError('来源备份尚未完成。')
    return backups._decorate(row)


@login_required
@never_cache
@require_GET
@transaction.non_atomic_requests
@sensitive_variables()
def prepare(request,target_key,backup_id):
    try:
        target,backup_client,client,installation,binding=_current(request,target_key)
        source=_source(backup_client,backup_id,installation,binding)
        cap=client.capability(str(backup_id),installation,**binding)
        targets=[r for r in cap['targets'] if r['expires_at']>time.time()]
        return views._render(request,'restore_prepare',{'page_title':'还原到空目标','target':target,'source':source,
            'supported':cap['supported'] and bool(targets),'targets':targets,
            'review_url':_url(target_key,'review',backup_id=backup_id),
            'backup_url':backups._url(target_key,backup_id),'history_url':_url(target_key)})
    except InstallationUnavailable:return _error(request,target_key,unavailable=True)
    except (ValueError,KeyError,TypeError):return _error(request,target_key)


@login_required
@never_cache
@require_POST
@transaction.non_atomic_requests
@sensitive_variables()
def review(request,target_key,backup_id):
    try:
        _fields(request,('target_id',));selected,backup_client,client,installation,binding=_current(request,target_key)
        source=_source(backup_client,backup_id,installation,binding)
        cap=client.capability(str(backup_id),installation,**binding)
        target=next((r for r in cap['targets'] if r['id']==request.POST.get('target_id') and r['expires_at']>time.time()),None)
        if not cap['supported'] or target is None:raise ValueError('空目标不可用。')
        intent=signing.dumps({'target':selected.key,'instance':selected.instance_id,'installation':installation,
            'backup':str(backup_id),'empty_target':target['id'],'session':binding['session_digest'],
            'key':'host-restore-'+secrets.token_hex(24)},salt=SALT)
        return views._render(request,'restore_review',{'page_title':'核对还原影响','target':selected,'empty_target':target,
            'source':source,'intent':intent,'submit_url':_url(target_key,'create',backup_id=backup_id),
            'back_url':_url(target_key,'prepare',backup_id=backup_id)})
    except InstallationUnavailable:return _error(request,target_key,unavailable=True)
    except (ValueError,KeyError,TypeError):return _error(request,target_key)


@login_required
@never_cache
@require_POST
@transaction.non_atomic_requests
@sensitive_variables()
def create(request,target_key,backup_id):
    intent=request.POST.get('intent','')
    try:
        _fields(request,('intent','confirmed'))
        if request.POST.get('confirmed')!='yes':raise ValueError('请确认本次还原。')
        selected,backup_client,client,installation,binding=_current(request,target_key)
        data=signing.loads(intent,salt=SALT)
        expected={'target':selected.key,'instance':selected.instance_id,'installation':installation,
                  'backup':str(backup_id),'session':binding['session_digest']}
        if not isinstance(data,dict) or any(data.get(k)!=v for k,v in expected.items()):raise ValueError('确认已失效。')
        row=client.restore_key(data['key'],str(backup_id),data['empty_target'],installation,**binding)
        if row is None:
            signing.loads(intent,salt=SALT,max_age=600)
            _source(backup_client,backup_id,installation,binding)
            row=client.create(data['key'],str(backup_id),data['empty_target'],installation,**binding)
        return redirect(_url(target_key,'detail',restore_id=row['id']))
    except InstallationUnavailable:return _error(request,target_key,unavailable=True,intent=intent,backup_id=backup_id)
    except (ValueError,KeyError,TypeError,signing.BadSignature):return _error(request,target_key)


@login_required
@never_cache
@require_GET
@transaction.non_atomic_requests
@sensitive_variables()
def history(request,target_key):
    try:
        target,source_client,client,installation,binding=_current(request,target_key)
        page=client.records(installation,cursor=request.GET.get('cursor') or None,**binding)
        page={**page,'records':[{**r,'status_label':LABELS[r['status']]} for r in page['records']]}
        return views._render(request,'restores',{'page_title':'还原记录','target':target,'page':page,
            'backup_url':'' if _reference_mode(source_client) else backups._url(target_key)})
    except InstallationUnavailable:return _error(request,target_key,unavailable=True)
    except (ValueError,KeyError,TypeError):return _error(request,target_key)


@login_required
@never_cache
@require_GET
@transaction.non_atomic_requests
@sensitive_variables()
def detail(request,target_key,restore_id):
    try:
        target,source_client,client,installation,binding=_current(request,target_key)
        row=client.record(str(restore_id),installation,**binding)
        available=client.reconcile_available(installation)
        latest=client.followup_latest(str(restore_id),installation,**binding) if available else None
        processing=bool(latest and latest['status'] in ('queued','running'))
        can_reconcile=available and row['status']=='needs_recovery' and row['phase']=='inspect_required' and not processing
        intent=signing.dumps({'target':target.key,'instance':target.instance_id,'installation':installation,
            'restore':str(restore_id),'epoch':row['epoch'],'session':binding['session_digest'],
            'key':'host-restore-followup-'+secrets.token_hex(24)},salt=FOLLOWUP_SALT) if can_reconcile else ''
        from .activation import context as activation_context
        from .upgrades import entry_url
        return views._render(request,'restore_detail',{'page_title':'还原任务','target':target,'restore':row,
            'title':LABELS[row['status']],'pending':row['status'] in ('queued','running') or processing,
            'followup':latest,'followup_label':FOLLOWUP_LABELS[latest['status']] if latest else '',
            'can_reconcile':can_reconcile,'followup_intent':intent,'reconcile_url':_url(target_key,'reconcile',restore_id=restore_id),
            'history_url':_url(target_key),'source_url':'' if _reference_mode(source_client) else backups._url(target_key,row['source_backup_id']),
            'upgrade_url':entry_url(target,row.get('deployment_id')),
            **activation_context(request,target,installation,row,latest,binding)})
    except InstallationUnavailable:return _error(request,target_key,unavailable=True)
    except (ValueError,KeyError,TypeError):return _error(request,target_key)


@login_required
@never_cache
@require_POST
@transaction.non_atomic_requests
@sensitive_variables()
def reconcile(request,target_key,restore_id):
    intent=request.POST.get('intent','');unavailable=False
    try:
        _fields(request,('intent','confirmed'))
        if request.POST.get('confirmed')!='yes':raise ValueError('请确认处理原任务。')
        selected,_,client,installation,binding=_current(request,target_key)
        data=signing.loads(intent,salt=FOLLOWUP_SALT)
        expected={'target':selected.key,'instance':selected.instance_id,'installation':installation,
                  'restore':str(restore_id),'session':binding['session_digest']}
        if (not isinstance(data,dict) or any(data.get(k)!=v for k,v in expected.items())
                or type(data.get('epoch')) is not int or data['epoch']<1):raise ValueError('确认不属于当前原任务或会话。')
        row=client.followup_key(data['key'],str(restore_id),installation,data['epoch'],**binding)
        if row is None:
            signing.loads(intent,salt=FOLLOWUP_SALT,max_age=600)
            row=client.reconcile(data['key'],str(restore_id),installation,data['epoch'],**binding)
        if row.get('action')!='reconcile_original':raise ValueError('核对动作不匹配。')
        return redirect(_url(target_key,'detail',restore_id=restore_id))
    except InstallationUnavailable:unavailable=True
    except (ValueError,KeyError,TypeError,signing.BadSignature):pass
    return views._render(request,'restore_followup_error',{'page_title':'原任务核对','unavailable':unavailable,
        'intent':intent if unavailable else '','submit_url':_url(target_key,'reconcile',restore_id=restore_id),
        'back_url':_url(target_key,'detail',restore_id=restore_id)},status=503 if unavailable else 400)
