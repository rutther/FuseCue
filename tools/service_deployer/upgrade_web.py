"""Authenticated PC upgrade history/review pages; only narrow peer RPC calls."""
import secrets
from urllib.parse import quote
from django.core import signing
from django.shortcuts import redirect,render
from django.views.decorators.http import require_GET,require_POST
from . import web
from .agent_rpc import AgentUnavailable
from .recovery_web import _fields
from .upgrade_authority_web import binding as _binding
from .upgrade_ui_protocol import UpgradePeer,UpgradePeerError,validate_retry_intent

SALT='installer-upgrade-review-intent-v1'
CLEANUP_SALT='installer-upgrade-cleanup-intent-v1'
RETRY_SALT='installer-upgrade-preflight-retry-v1'


def _base(deployment):return '/applications/'+quote(deployment,safe='')+'/upgrades/'


def _peer(deployment):
    runtime=web._runtime
    if not runtime.upgrade_reviews or runtime.agent_client is None:
        raise UpgradePeerError('当前代理尚未开放原升级核对页面。')
    return UpgradePeer(runtime.agent_client.call,deployment,enabled=True,recovery_enabled=runtime.upgrade_recoveries,
        cleanup_enabled=runtime.upgrade_cleanup,retry_enabled=runtime.upgrade_retry)


def _error(request,back,*,unavailable=False,intent=''):
    return render(request,'installer/upgrade_error.html',{'back_url':back,'unavailable':unavailable,
        'intent':intent,'submit_url':request.path},status=503 if unavailable else 400)


@web.guarded
@require_GET
def history(request,deployment_id):
    back='/storage/'
    try:
        peer=_peer(deployment_id);binding=_binding(request);catalog=peer.catalog(**binding)
        rows=peer.history(cursor=request.GET.get('cursor') or None,**binding)
        for row in rows['entries']:
            row['detail_url']=_base(deployment_id)+row['id']+'/'
            row['target_label']=catalog['target_versions'].get(row['target_release'],row['target_release'][:12])
        return render(request,'installer/upgrade_history.html',{'deployment_id':deployment_id,**catalog,**rows,
            'back_url':back,'next_url':_base(deployment_id)+'?cursor='+rows['next_cursor'] if rows['next_cursor'] else ''})
    except (AgentUnavailable,UpgradePeerError):return _error(request,back,unavailable=True)
    except (ValueError,KeyError,TypeError):return _error(request,back)


@web.guarded
@require_GET
def detail(request,deployment_id,upgrade_id):
    back=_base(deployment_id)
    try:
        binding=_binding(request);context=_peer(deployment_id).detail(str(upgrade_id),**binding)
        parent=context['upgrade']
        intent=signing.dumps({'deployment':deployment_id,'upgrade':parent['id'],'epoch':parent['epoch'],
            'session':binding['session_digest'],'key':'upgrade-review-'+secrets.token_hex(24)},salt=SALT) if context['can_review'] else ''
        for action in context['recovery_actions']:
            action['intent']=signing.dumps({'deployment':deployment_id,'upgrade':parent['id'],'epoch':parent['epoch'],
                'session':binding['session_digest'],'key':'upgrade-recovery-'+secrets.token_hex(24),'action':action['action']},salt=SALT)
        cleanup_intent=signing.dumps({'deployment':deployment_id,'upgrade':parent['id'],
            'epoch':context['cleanup']['expected_epoch'],'session':binding['session_digest'],
            'key':'upgrade-cleanup-'+secrets.token_hex(24)},salt=CLEANUP_SALT) if context['can_cleanup'] else ''
        retry=context.get('retry')
        retry_intent=signing.dumps({'deployment':deployment_id,'upgrade':parent['id'],
            'epoch':parent['epoch'],'session':binding['session_digest'],'key':'upgrade-preflight-retry-'+secrets.token_hex(24),
            **{k:parent[k] for k in ('target_release','expected_head','operation_id','attempt_number')}},
            salt=RETRY_SALT) if context.get('can_retry') else ''
        return render(request,'installer/upgrade_detail.html',{**context,'intent':intent,'history_url':back,
            'retry_intent':retry_intent,'retry_submit_url':back+parent['id']+'/retry/',
            'retry_existing_url':back+retry['successor_id']+'/' if retry and retry['successor_id'] else '',
            'operation_url':back+parent['operation_id']+'/' if parent['attempt_number']>1 else '',
            'cleanup_intent':cleanup_intent,'cleanup_submit_url':back+parent['id']+'/cleanup/','authority_url':'/maintenance/upgrades/',
            'compensation_url':back+parent['id']+'/compensation/' if web._runtime.compensation_control and parent['status']=='needs_recovery' else '',
            'submit_url':back+parent['id']+'/review/'})
    except (AgentUnavailable,UpgradePeerError):return _error(request,back,unavailable=True)
    except (ValueError,KeyError,TypeError):return _error(request,back)


@web.guarded
@require_POST
def submit(request,deployment_id,upgrade_id):
    back=_base(deployment_id)+str(upgrade_id)+'/'
    intent=request.POST.get('intent','')
    try:
        _fields(request,{'intent','confirmed'})
        if request.POST.get('confirmed')!='yes':raise ValueError('请确认核对原升级。')
        data=signing.loads(intent,salt=SALT);binding=_binding(request)
        action=data.get('action') if isinstance(data,dict) else None
        fields={'deployment','upgrade','epoch','session','key'}|({'action'} if action is not None else set())
        if (not isinstance(data,dict) or set(data)!=fields
                or data['deployment']!=deployment_id or data['upgrade']!=str(upgrade_id)
                or data['session']!=binding['session_digest'] or type(data['epoch']) is not int or data['epoch']<1):
            raise ValueError('核对意图不属于当前部署、原请求或会话。')
        peer=_peer(deployment_id);parent=peer.record(str(upgrade_id),**binding)
        queued=(peer.recovery_by_key(data['key'],parent,action,**binding) if action is not None else peer.by_key(data['key'],parent,**binding))
        if queued is None:
            signing.loads(intent,salt=SALT,max_age=600)
            cap=peer.recovery_capability(parent,**binding) if action is not None else peer.capability(parent,**binding)
            if not cap['supported'] or parent['epoch']!=data['epoch']:raise ValueError('原升级状态已经变化。')
            queued=(peer.recovery_submit(data['key'],parent,data['epoch'],action,**binding) if action is not None
                else peer.submit(data['key'],parent,data['epoch'],**binding))
        if queued['expected_epoch']!=data['epoch']:raise ValueError('响应不属于本次核对。')
        return redirect(back)
    except (AgentUnavailable,UpgradePeerError):return _error(request,back,unavailable=True,intent=intent)
    except (ValueError,KeyError,TypeError,signing.BadSignature):return _error(request,back)


@web.guarded
@require_POST
def retry_submit(request,deployment_id,upgrade_id):
    back=_base(deployment_id)+str(upgrade_id)+'/'
    intent=request.POST.get('intent','')
    try:
        _fields(request,{'intent','confirmed'})
        if request.POST.get('confirmed')!='yes':raise ValueError('请确认创建新的升级尝试。')
        binding=_binding(request);peer=_peer(deployment_id);parent=peer.record(str(upgrade_id),**binding)
        data=signing.loads(intent,salt=RETRY_SALT)
        validate_retry_intent(data,parent,{'deployment':deployment_id,'upgrade':str(upgrade_id),'session':binding['session_digest']})
        queued=peer.retry_by_key(data['key'],parent,**binding)
        if queued is None:
            signing.loads(intent,salt=RETRY_SALT,max_age=600)
            if parent['epoch']!=data['epoch']:raise ValueError('原前检状态已变化。')
            queued=peer.retry_submit(data['key'],parent,data['epoch'],**binding)
        return redirect(_base(deployment_id)+queued['id']+'/')
    except (AgentUnavailable,UpgradePeerError):return _error(request,back,unavailable=True,intent=intent)
    except (ValueError,KeyError,TypeError,signing.BadSignature):return _error(request,back)


@web.guarded
@require_POST
def cleanup_submit(request,deployment_id,upgrade_id):
    back=_base(deployment_id)+str(upgrade_id)+'/'
    intent=request.POST.get('intent','')
    try:
        _fields(request,{'intent','confirmed'})
        if request.POST.get('confirmed')!='yes':raise ValueError('请确认仅完成原发布收尾。')
        data=signing.loads(intent,salt=CLEANUP_SALT);binding=_binding(request)
        scope={'deployment':deployment_id,'upgrade':str(upgrade_id),'session':binding['session_digest']}
        if (not isinstance(data,dict) or set(data)!=set(scope)|{'epoch','key'}
                or any(data[k]!=v for k,v in scope.items()) or type(data['epoch']) is not int or data['epoch']<1):
            raise ValueError('收尾确认不属于当前原升级、部署或会话。')
        peer=_peer(deployment_id);parent=peer.record(str(upgrade_id),**binding)
        found=peer.cleanup_by_key(data['key'],parent,**binding)
        if found is None:
            signing.loads(intent,salt=CLEANUP_SALT,max_age=600)
            found=peer.cleanup_submit(data['key'],parent,data['epoch'],**binding)
        if found['expected_epoch']!=data['epoch']:raise ValueError('收尾响应不是同一维护代次。')
        return redirect(back)
    except (AgentUnavailable,UpgradePeerError):return _error(request,back,unavailable=True,intent=intent)
    except (ValueError,KeyError,TypeError,signing.BadSignature):return _error(request,back)
