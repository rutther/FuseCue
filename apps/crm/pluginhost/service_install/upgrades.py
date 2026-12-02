"""Host PC pages sharing the standalone installer's public upgrade contract."""
import secrets
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db import transaction
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_GET,require_POST
from . import backups,views,upgrade_client
from .client import InstallationUnavailable
from .recovery import _fields
from .upgrade_ui_protocol import UpgradePeerError,validate_retry_intent
from .authority import HostUpgradeBindings

SALT='host-upgrade-review-intent-v1'
CLEANUP_SALT='host-upgrade-cleanup-intent-v1'
RETRY_SALT='host-upgrade-preflight-retry-v1'
CREATE_SALT='host-upgrade-create-v1'


def entry_url(selected,deployment_id):
    """Optional navigation never pretends an old peer supports the new API."""
    if not deployment_id:return ''
    try:
        catalog=upgrade_client.UpgradeClient(selected).catalog()
        return _url(selected.key,deployment_id) if upgrade_client.review_available(catalog) else ''
    except (InstallationUnavailable,ValueError):return ''


def _url(target_key,deployment_id,upgrade_id=None,*,submit=False):
    values={'target_key':target_key,'deployment_id':deployment_id}
    if upgrade_id:values['upgrade_id']=upgrade_id
    return reverse('console:system_service_upgrade_'+('submit' if submit else 'detail' if upgrade_id else 'history'),kwargs=values)


def _peer(request,target_key,deployment_id):
    selected,_,installation,hints=backups._current(request,target_key,allow_restore_reference=True)
    binding=HostUpgradeBindings(request,selected,installation,hints).binding(write=request.method=='POST')
    peer=upgrade_client.UpgradeClient(selected).peer(deployment_id,installation)
    return selected,installation,binding,peer


def current_summary(request,target_key,deployment_id):
    """Read the current published head; never issue write authority on GET."""
    _,_,binding,peer=_peer(request,target_key,deployment_id)
    catalog=peer.catalog(**binding)
    return {key:catalog[key] for key in ('current_version','current_release','maintenance_pending')}


def _error(request,back,*,unavailable=False,intent=''):
    return views._render(request,'upgrade_error',{'page_title':'应用版本与升级记录','back_url':back,
        'unavailable':unavailable,'intent':intent,'submit_url':request.path},status=503 if unavailable else 400)


@login_required
@never_cache
@require_GET
@transaction.non_atomic_requests
@sensitive_variables()
def history(request,target_key,deployment_id):
    back=reverse('console:system_service_install_setup',kwargs={'target_key':target_key})
    try:
        selected,installation,binding,peer=_peer(request,target_key,deployment_id)
        catalog=peer.catalog(**binding);page=peer.history(cursor=request.GET.get('cursor') or None,**binding)
        choices=[]
        if catalog['upgrade_available']:
            for row in catalog['available_versions']:
                intent=signing.dumps({'target':selected.key,'instance':selected.instance_id,'installation':installation,
                    'deployment':deployment_id,'session':binding['session_digest'],'head':catalog['expected_head'],
                    'release':row['release_digest'],'key':'host-upgrade-create-'+secrets.token_hex(24)},salt=CREATE_SALT)
                choices.append({'version':row['version'],'intent':intent})
        for row in page['entries']:
            row['detail_url']=_url(target_key,deployment_id,row['id'])
            row['target_label']=catalog['target_versions'].get(row['target_release'],row['target_release'][:12])
        return views._render(request,'upgrade_history',{'page_title':'应用版本与升级记录','target':selected,
            'deployment_id':deployment_id,**catalog,**page,'back_url':back,
            'upgrade_choices':choices,'create_url':_url(target_key,deployment_id)+'create/',
            'authority_url':reverse('console:system_service_maintenance_authority',kwargs={'target_key':target_key}),
            'next_url':_url(target_key,deployment_id)+'?cursor='+page['next_cursor'] if page['next_cursor'] else ''})
    except (InstallationUnavailable,UpgradePeerError):return _error(request,back,unavailable=True)
    except (ValueError,KeyError,TypeError):return _error(request,back)


@login_required
@never_cache
@require_POST
@transaction.non_atomic_requests
@sensitive_variables()
def create(request,target_key,deployment_id):
    back=_url(target_key,deployment_id);intent=request.POST.get('intent','')
    try:
        _fields(request,('intent','confirmed'))
        if request.POST.get('confirmed')!='yes':raise ValueError('请确认短暂维护升级。')
        selected,installation,binding,peer=_peer(request,target_key,deployment_id)
        data=signing.loads(intent,salt=CREATE_SALT)
        expected={'target':selected.key,'instance':selected.instance_id,'installation':installation,
            'deployment':deployment_id,'session':binding['session_digest']}
        if (not isinstance(data,dict) or set(data)!=set(expected)|{'head','release','key'}
                or any(data[k]!=v for k,v in expected.items())):raise ValueError('升级确认范围已变化。')
        queued=peer.create_by_key(data['key'],data['release'],data['head'],**binding)
        if queued is None:
            signing.loads(intent,salt=CREATE_SALT,max_age=600)
            catalog=peer.catalog(**binding)
            if (not catalog['upgrade_available'] or catalog['expected_head']!=data['head']
                    or data['release'] not in {r['release_digest'] for r in catalog['available_versions']}):
                raise ValueError('当前版本或批准范围已变化。')
            queued=peer.create(data['key'],data['release'],data['head'],**binding)
        return redirect(_url(target_key,deployment_id,queued['id']))
    except (InstallationUnavailable,UpgradePeerError):return _error(request,back,unavailable=True,intent=intent)
    except (ValueError,KeyError,TypeError,signing.BadSignature):return _error(request,back)


@login_required
@never_cache
@require_GET
@transaction.non_atomic_requests
@sensitive_variables()
def detail(request,target_key,deployment_id,upgrade_id):
    back=_url(target_key,deployment_id)
    try:
        selected,installation,binding,peer=_peer(request,target_key,deployment_id)
        context=peer.detail(str(upgrade_id),**binding);parent=context['upgrade']
        intent=signing.dumps({'target':selected.key,'instance':selected.instance_id,'installation':installation,
            'deployment':deployment_id,'upgrade':parent['id'],'epoch':parent['epoch'],'session':binding['session_digest'],
            'key':'host-upgrade-review-'+secrets.token_hex(24)},salt=SALT) if context['can_review'] else ''
        for action in context['recovery_actions']:
            action['intent']=signing.dumps({'target':selected.key,'instance':selected.instance_id,'installation':installation,
                'deployment':deployment_id,'upgrade':parent['id'],'epoch':parent['epoch'],'session':binding['session_digest'],
                'key':'host-upgrade-recovery-'+secrets.token_hex(24),'action':action['action']},salt=SALT)
        compensation_url=''
        cleanup_intent=signing.dumps({'target':selected.key,'instance':selected.instance_id,'installation':installation,
            'deployment':deployment_id,'upgrade':parent['id'],'epoch':context['cleanup']['expected_epoch'],
            'session':binding['session_digest'],'key':'host-upgrade-cleanup-'+secrets.token_hex(24)},
            salt=CLEANUP_SALT) if context['can_cleanup'] else ''
        if parent['status']=='needs_recovery':
            peer=upgrade_client.UpgradeClient(selected).compensation_peer(deployment_id,parent['id'],installation)
            if peer.enabled:
                from .compensation import url
                compensation_url=url(target_key,deployment_id,parent['id'])
        retry=context.get('retry')
        retry_intent=signing.dumps({'target':selected.key,'instance':selected.instance_id,'installation':installation,
            'deployment':deployment_id,'upgrade':parent['id'],'session':binding['session_digest'],'epoch':parent['epoch'],
            'key':'host-upgrade-preflight-retry-'+secrets.token_hex(24),
            **{k:parent[k] for k in ('target_release','expected_head','operation_id','attempt_number')}},
            salt=RETRY_SALT) if context.get('can_retry') else ''
        response=views._render(request,'upgrade_detail',{'page_title':'原升级记录','target':selected,**context,
            'retry_intent':retry_intent,'retry_submit_url':_url(target_key,deployment_id,parent['id'])+'retry/',
            'retry_existing_url':_url(target_key,deployment_id,retry['successor_id']) if retry and retry['successor_id'] else '',
            'operation_url':_url(target_key,deployment_id,parent['operation_id']) if parent['attempt_number']>1 else '',
            'cleanup_intent':cleanup_intent,'cleanup_submit_url':_url(target_key,deployment_id,parent['id'])+'cleanup/',
            'authority_url':reverse('console:system_service_maintenance_authority',kwargs={'target_key':target_key}),
            'compensation_url':compensation_url,
            'intent':intent,'history_url':back,'submit_url':_url(target_key,deployment_id,parent['id'],submit=True)})
        if context['pending']:response['Refresh']='5'
        return response
    except (InstallationUnavailable,UpgradePeerError):return _error(request,back,unavailable=True)
    except (ValueError,KeyError,TypeError):return _error(request,back)


@login_required
@never_cache
@require_POST
@transaction.non_atomic_requests
@sensitive_variables()
def submit(request,target_key,deployment_id,upgrade_id):
    back=_url(target_key,deployment_id,str(upgrade_id));intent=request.POST.get('intent','')
    try:
        _fields(request,('intent','confirmed'))
        if request.POST.get('confirmed')!='yes':raise ValueError('请确认核对原升级。')
        selected,installation,binding,peer=_peer(request,target_key,deployment_id)
        data=signing.loads(intent,salt=SALT)
        expected={'target':selected.key,'instance':selected.instance_id,'installation':installation,
            'deployment':deployment_id,'upgrade':str(upgrade_id),'session':binding['session_digest']}
        action=data.get('action') if isinstance(data,dict) else None
        fields=set(expected)|{'epoch','key'}|({'action'} if action is not None else set())
        if (not isinstance(data,dict) or set(data)!=fields
                or any(data[k]!=v for k,v in expected.items()) or type(data['epoch']) is not int or data['epoch']<1):
            raise ValueError('确认不属于当前部署、原请求或会话。')
        parent=peer.record(str(upgrade_id),**binding)
        queued=peer.recovery_by_key(data['key'],parent,action,**binding) if action is not None else peer.by_key(data['key'],parent,**binding)
        if queued is None:
            signing.loads(intent,salt=SALT,max_age=600)
            cap=peer.recovery_capability(parent,**binding) if action is not None else peer.capability(parent,**binding)
            if not cap['supported'] or parent['epoch']!=data['epoch']:raise ValueError('原升级状态已经变化。')
            queued=(peer.recovery_submit(data['key'],parent,data['epoch'],action,**binding) if action is not None
                else peer.submit(data['key'],parent,data['epoch'],**binding))
        if queued['expected_epoch']!=data['epoch']:raise ValueError('响应不属于本次核对。')
        return redirect(back)
    except (InstallationUnavailable,UpgradePeerError):return _error(request,back,unavailable=True,intent=intent)
    except (ValueError,KeyError,TypeError,signing.BadSignature):return _error(request,back)


@login_required
@never_cache
@require_POST
@transaction.non_atomic_requests
@sensitive_variables()
def retry_submit(request,target_key,deployment_id,upgrade_id):
    back=_url(target_key,deployment_id,str(upgrade_id));intent=request.POST.get('intent','')
    try:
        _fields(request,('intent','confirmed'))
        if request.POST.get('confirmed')!='yes':raise ValueError('请确认创建新的升级尝试。')
        selected,installation,binding,peer=_peer(request,target_key,deployment_id)
        parent=peer.record(str(upgrade_id),**binding);data=signing.loads(intent,salt=RETRY_SALT)
        validate_retry_intent(data,parent,{'target':selected.key,'instance':selected.instance_id,'installation':installation,
            'deployment':deployment_id,'upgrade':str(upgrade_id),'session':binding['session_digest']})
        queued=peer.retry_by_key(data['key'],parent,**binding)
        if queued is None:
            signing.loads(intent,salt=RETRY_SALT,max_age=600)
            if parent['epoch']!=data['epoch']:raise ValueError('原前检状态已变化。')
            queued=peer.retry_submit(data['key'],parent,data['epoch'],**binding)
        return redirect(_url(target_key,deployment_id,queued['id']))
    except (InstallationUnavailable,UpgradePeerError):return _error(request,back,unavailable=True,intent=intent)
    except (ValueError,KeyError,TypeError,signing.BadSignature):return _error(request,back)


@login_required
@never_cache
@require_POST
@transaction.non_atomic_requests
@sensitive_variables()
def cleanup_submit(request,target_key,deployment_id,upgrade_id):
    back=_url(target_key,deployment_id,str(upgrade_id));intent=request.POST.get('intent','')
    try:
        _fields(request,('intent','confirmed'))
        if request.POST.get('confirmed')!='yes':raise ValueError('请确认仅完成原发布收尾。')
        selected,installation,binding,peer=_peer(request,target_key,deployment_id)
        data=signing.loads(intent,salt=CLEANUP_SALT)
        scope={'target':selected.key,'instance':selected.instance_id,'installation':installation,
            'deployment':deployment_id,'upgrade':str(upgrade_id),'session':binding['session_digest']}
        if (not isinstance(data,dict) or set(data)!=set(scope)|{'epoch','key'}
                or any(data[k]!=v for k,v in scope.items()) or type(data['epoch']) is not int or data['epoch']<1):
            raise ValueError('收尾确认不属于当前目标、原升级或会话。')
        parent=peer.record(str(upgrade_id),**binding)
        found=peer.cleanup_by_key(data['key'],parent,**binding)
        if found is None:
            signing.loads(intent,salt=CLEANUP_SALT,max_age=600)
            found=peer.cleanup_submit(data['key'],parent,data['epoch'],**binding)
        if found['expected_epoch']!=data['epoch']:raise ValueError('收尾响应不是同一维护代次。')
        return redirect(back)
    except (InstallationUnavailable,UpgradePeerError):return _error(request,back,unavailable=True,intent=intent)
    except (ValueError,KeyError,TypeError,signing.BadSignature):return _error(request,back)
