"""Deployment-authorized local activation in the existing host restore page."""
import secrets
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db import transaction
from django.shortcuts import redirect
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_POST
from . import restores,views,activation_client
from .client import InstallationUnavailable
from .recovery import _fields

SALT='host-local-activation-v1'
LABELS={'queued':'本地启用已排队','running':'正在启用本地使用','succeeded':'本地启用已完成',
        'needs_recovery':'启用结果待核对','failed':'本次启用未完成'}


def context(request,target,installation,row,followup,binding):
    client=activation_client.ActivationClient(target)
    if not client.available(installation):return {}
    capability=client.capability(row['id'],installation,**binding)
    if capability['root_epoch']!=row['epoch']:raise InstallationUnavailable('启用状态在读取期间已变化，请刷新原任务。')
    latest=client.latest(row['id'],installation,**binding)
    if followup is None:followup=client.followup_latest(row['id'],installation,**binding)
    processing=bool(followup and followup['status'] in ('queued','running'))
    active=bool(latest and latest['status'] in ('queued','running'))
    action='activate' if capability['supported'] and row['status']=='awaiting_activation' else (
        'activation-reconcile' if capability['reconcile_supported'] and row['phase']=='activation_inspect_required' else '')
    if capability.get('application_supported') and row['phase']=='local_enabled':action='start-local-app'
    if active or processing:action=''
    intent=signing.dumps({'target':target.key,'instance':target.instance_id,'installation':installation,
        'restore':row['id'],'epoch':row['epoch'],'session':binding['session_digest'],'action':action,
        'key':'host-local-activation-'+secrets.token_hex(24)},salt=SALT) if action else ''
    title=LABELS[latest['status']] if active else ('启用结果待核对' if row['phase']=='activation_inspect_required'
        else restores.LABELS[row['status']])
    if processing and followup.get('action')=='reconcile_activation':
        title='启用结果核对已排队' if followup['status']=='queued' else '正在核对原启用结果'
    if row['phase']=='application_inspect_required':title='本地应用启动结果待核对'
    elif row['phase']=='local_ready':title='本地应用已就绪'
    if processing and followup.get('action')=='start_local':
        title='本地应用启动已排队' if followup['status']=='queued' else '正在启动本地应用'
    return {'title':title,'activation':latest,'activation_label':LABELS[latest['status']] if latest else '',
        'activation_pending':active,'activation_intent':intent,'activation_action':action,
        'application_url':capability.get('application_url',''),
        'activation_submit':restores._url(target.key,{'activate':'activate','activation-reconcile':'activation_reconcile',
            'start-local-app':'start_local_app'}.get(action),restore_id=row['id']) if action else '',
        'pending':row['status'] in ('queued','running') or active or processing,
        'followup':followup,'followup_label':restores.FOLLOWUP_LABELS[followup['status']] if followup else ''}


@login_required
@never_cache
@require_POST
@transaction.non_atomic_requests
@sensitive_variables()
def submit(request,target_key,restore_id,action):
    intent=request.POST.get('intent','');back=restores._url(target_key,'detail',restore_id=restore_id)
    try:
        _fields(request,('intent','confirmed'))
        if request.POST.get('confirmed')!='yes' or action not in ('activate','activation-reconcile','start-local-app'):raise ValueError('请确认本次动作。')
        target,_,_,installation,binding=restores._current(request,target_key)
        data=signing.loads(intent,salt=SALT)
        expected={'target':target.key,'instance':target.instance_id,'installation':installation,
            'restore':str(restore_id),'session':binding['session_digest'],'action':action}
        if (not isinstance(data,dict) or any(data.get(k)!=v for k,v in expected.items())
                or type(data.get('epoch')) is not int or data['epoch']<1):raise ValueError('确认不属于当前部署会话或原任务。')
        client=activation_client.ActivationClient(target);recover=action=='activation-reconcile'
        extra={'application':True} if action=='start-local-app' else {}
        queued=client.by_key(data['key'],str(restore_id),installation,data['epoch'],reconcile=recover,**extra,**binding)
        if queued is None:
            signing.loads(intent,salt=SALT,max_age=600)
            queued=client.activate(data['key'],str(restore_id),installation,data['epoch'],reconcile=recover,**extra,**binding)
        if (queued.get('restore_id')!=str(restore_id) or queued.get('installation_id')!=installation
                or queued.get('expected_epoch')!=data['epoch'] or (recover and queued.get('action')!='reconcile_activation')
                or (action=='start-local-app' and queued.get('action')!='start_local')):
            raise InstallationUnavailable('响应不属于本次原任务或确认动作。')
        return redirect(back)
    except InstallationUnavailable:
        return views._render(request,'activation_error',{'page_title':'本地启用','unavailable':True,'intent':intent,
            'submit_url':request.path,'back_url':back},status=503)
    except (ValueError,KeyError,TypeError,signing.BadSignature):
        return views._render(request,'activation_error',{'page_title':'本地启用','back_url':back},status=400)
