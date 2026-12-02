"""Current maintenance confirmation for local activation and original readback."""
import secrets
from django.core import signing
from django.shortcuts import render,redirect
from django.views.decorators.http import require_POST
from . import web
from .recovery_web import _binding,_fields,_operation
from .agent_rpc import AgentUnavailable

SALT='installer-local-activation-v1'
LABELS={'queued':'本地启用已排队','running':'正在启用本地使用','succeeded':'本地启用已完成',
        'needs_recovery':'启用结果待核对','failed':'本次启用未完成'}


def _base(installation,restore_id):return '/operations/'+installation+'/restores/'+restore_id+'/'


def _scope(value,installation,restore_id):
    if not isinstance(value,dict) or value.get('installation_id')!=installation or value.get('restore_id')!=restore_id:
        raise ValueError('启用响应不属于当前安装和原还原任务。')
    return value


def context(request,operation,row,followup):
    if not web._runtime.restore_activation:return {}
    binding=_binding(request);identity=operation['id'];restore=row['id']
    values={'restore_id':restore,'installation_id':identity,**binding}
    client=web._runtime.agent_client
    capability=_scope(client.call('restore_activation_capability',values),identity,restore)
    if capability.get('protocol')!=1 or capability.get('asynchronous') is not True or capability.get('root_epoch')!=row['epoch']:
        raise ValueError('启用能力或原任务代次无法核对。')
    latest=client.call('restore_activation_latest',values)
    if latest is not None:
        _scope(latest,identity,restore)
        if latest.get('status') not in LABELS:raise ValueError('启用状态无法核对。')
    if followup is None:
        followup=client.call('restore_resume_latest',values)
        if followup is not None:_scope(followup,identity,restore)
    processing=bool(followup and followup['status'] in ('queued','running'))
    active=bool(latest and latest['status'] in ('queued','running'))
    action='activate' if capability.get('supported') is True and row['status']=='awaiting_activation' else (
        'activation-reconcile' if capability.get('reconcile_supported') is True and row['phase']=='activation_inspect_required' else '')
    if capability.get('application_supported') is True and row['phase']=='local_enabled':action='start-local-app'
    if processing or active:action=''
    intent=signing.dumps({'installation':identity,'restore':restore,'epoch':row['epoch'],'action':action,
        'session':binding['session_digest'],'key':'local-activation-'+secrets.token_hex(24)},salt=SALT) if action else ''
    from .restore_web import FOLLOWUP_LABELS,LABELS as RESTORE_LABELS
    title=LABELS[latest['status']] if active else ('启用结果待核对' if row['phase']=='activation_inspect_required'
        else RESTORE_LABELS.get(row['status'],'状态待核对'))
    if processing and followup.get('action')=='reconcile_activation':
        title='启用结果核对已排队' if followup['status']=='queued' else '正在核对原启用结果'
    if row['phase']=='application_inspect_required':title='本地应用启动结果待核对'
    elif row['phase']=='local_ready':title='本地应用已就绪'
    if processing and followup.get('action')=='start_local':
        title='本地应用启动已排队' if followup['status']=='queued' else '正在启动本地应用'
    return {'title':title,'activation':latest,'activation_label':LABELS[latest['status']] if latest else '',
        'activation_pending':active,'followup':followup,'followup_label':FOLLOWUP_LABELS[followup['status']] if followup else '',
        'application_url':capability.get('application_url',''),
        'activation_intent':intent,'activation_action':action,'activation_submit':_base(identity,restore)+action+'/' if action else '',
        'pending':row['status'] in ('queued','running') or processing or active}


@web.guarded
@require_POST
def submit(request,installation_id,restore_id,action):
    intent=request.POST.get('intent','');back='/'
    try:
        _fields(request,('intent','confirmed'))
        if request.POST.get('confirmed')!='yes' or action not in ('activate','activation-reconcile','start-local-app'):raise ValueError('请明确确认本次动作。')
        from .restore_web import _restore_context
        operation=_restore_context(request,str(installation_id));identity=operation['id'];restore=str(restore_id)
        back=_base(identity,restore);binding=_binding(request);data=signing.loads(intent,salt=SALT)
        expected={'installation':identity,'restore':restore,'session':binding['session_digest'],'action':action}
        if (not isinstance(data,dict) or any(data.get(k)!=v for k,v in expected.items())
                or type(data.get('epoch')) is not int or data['epoch']<1):raise ValueError('确认不属于当前原任务或会话。')
        client=web._runtime.agent_client
        lookup='restore_activation_key' if action=='activate' else 'restore_resume_key'
        queued=client.call(lookup,{'request_key':data['key'],**binding})
        if queued is None:
            signing.loads(intent,salt=SALT,max_age=600)
            if not web._runtime.restore_activation:raise ValueError('当前代理未开放本地启用。')
            values={'installation_id':identity,'expected_epoch':data['epoch'],'request_key':data['key'],**binding}
            if action=='activate':
                queued=client.call('restore_activate_local',{**values,'restore_id':restore,'confirmation':'ENABLE LOCAL USE ONLY'})
            elif action=='start-local-app':
                queued=client.call('restore_start_local_app',{**values,'id':restore,'confirmation':'START LOCAL APPLICATION ONLY'})
            else:
                queued=client.call('restore_reconcile_activation',{**values,'id':restore,'confirmation':'RECONCILE ORIGINAL ACTIVATION'})
        _scope(queued,identity,restore)
        if (queued.get('expected_epoch')!=data['epoch'] or
                (action=='activation-reconcile' and queued.get('action')!='reconcile_activation') or
                (action=='start-local-app' and queued.get('action')!='start_local')):
            raise ValueError('响应不属于本次确认的动作或代次。')
        return redirect(back)
    except AgentUnavailable:
        return render(request,'installer/activation_error.html',{'unavailable':True,'intent':intent,
            'back_url':back,'submit_url':request.path},status=503)
    except (ValueError,KeyError,TypeError,signing.BadSignature):
        return render(request,'installer/activation_error.html',{'back_url':back},status=400)
