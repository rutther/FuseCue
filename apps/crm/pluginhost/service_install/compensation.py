"""Main-system PC recovery management over the shared bounded peer protocol."""
import secrets
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db import transaction
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters,sensitive_variables
from django.views.decorators.http import require_http_methods
from . import views,upgrades,upgrade_client
from .client import InstallationUnavailable
from .compensation_ui_protocol import UpgradePeerError
from .recovery import _fields

SALT='host-compensation-intent-v1'


def url(target_key,deployment,original):
    return reverse('console:system_service_compensation',kwargs={
        'target_key':target_key,'deployment_id':deployment,'upgrade_id':original})


@login_required
@never_cache
@require_http_methods(['GET','POST'])
@transaction.non_atomic_requests
@sensitive_post_parameters('intent')
@sensitive_variables()
def panel(request,target_key,deployment_id,upgrade_id):
    original=str(upgrade_id)
    intent=request.POST.get('intent','')
    back=upgrades._url(target_key,deployment_id,original)
    try:
        selected,installation,binding,_=upgrades._peer(request,target_key,deployment_id)
        peer=upgrade_client.UpgradeClient(selected).compensation_peer(deployment_id,original,installation)
        scope={'target':selected.key,'instance':selected.instance_id,'installation':installation,
               'deployment':deployment_id,'original':original,'session':binding['session_digest']}
        if request.method=='POST':
            _fields(request,('intent','confirmed'))
            if request.POST.get('confirmed')!='yes':raise ValueError('需要确认原恢复动作。')
            value=signing.loads(intent,salt=SALT)
            if (not isinstance(value,dict) or set(value)!=set(scope)|{'operation','kind','epoch','key'}
                    or any(value[k]!=v for k,v in scope.items()) or not isinstance(value['key'],str)
                    or not value['key'].startswith('host-compensation-') or len(value['key'])>100):
                raise ValueError('恢复确认不属于当前目标、原升级和会话。')
            found=peer.lookup(value['kind'],value['key'],value['epoch'],value['operation'],**binding)
            if found is None:
                signing.loads(intent,salt=SALT,max_age=600)
                peer.submit_action(value['kind'],value['key'],value['epoch'],value['operation'],**binding)
            return redirect(url(target_key,deployment_id,original))
        state=peer.status(**binding)
        if state is None:raise UpgradePeerError('目标尚未开放兼容代码恢复。')
        for action in state['actions']:
            action['intent']=signing.dumps(scope|{'kind':action['kind'],'epoch':state['expected_epoch'],
                'operation':state['operation']['id'] if state['operation'] else None,
                'key':'host-compensation-'+secrets.token_hex(24)},salt=SALT)
        response=views._render(request,'compensation',{'page_title':state['label'],'target':selected,'state':state,
            'original_id':original,'deployment_id':deployment_id,'back_url':back,
            'authority_url':reverse('console:system_service_maintenance_authority',kwargs={'target_key':target_key})})
        if state['pending']:response['Refresh']='5'
        return response
    except (InstallationUnavailable,UpgradePeerError):
        return views._render(request,'compensation_error',{'page_title':'暂时无法确认恢复提交',
            'unavailable':True,'intent':intent,'submit_url':request.path,
            'back_url':url(target_key,deployment_id,original)},status=503)
    except (ValueError,KeyError,TypeError,signing.BadSignature):
        return views._render(request,'compensation_error',{'page_title':'本次恢复动作未提交',
            'back_url':url(target_key,deployment_id,original)},status=400)
