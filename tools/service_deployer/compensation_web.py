"""Explicit compensation/cleanup management; pages never run native work."""
import secrets
from urllib.parse import quote
from django.core import signing
from django.shortcuts import redirect,render
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods
from . import web
from .agent_rpc import AgentUnavailable
from .compensation_ui_protocol import CompensationPeer,UpgradePeerError,feature_available
from .recovery_web import _fields
from .upgrade_authority_web import binding as _binding

SALT='installer-compensation-intent-v1'


def url(deployment,original):
    return '/applications/'+quote(deployment,safe='')+'/upgrades/'+str(original)+'/compensation/'


def _peer(deployment,original):
    runtime=web._runtime
    if runtime.agent_client is None:raise AgentUnavailable('维护代理未连接。')
    catalog=runtime.agent_client.call('catalog',{})
    if catalog.get('instance_id')!=runtime.storage.target_instance:raise UpgradePeerError('部署实例已经变化。')
    return CompensationPeer(runtime.agent_client.call,deployment,original,enabled=feature_available(catalog))


@web.guarded
@require_http_methods(['GET','POST'])
@sensitive_post_parameters('intent')
def panel(request,deployment_id,upgrade_id):
    original=str(upgrade_id)
    back='/applications/'+quote(deployment_id,safe='')+'/upgrades/'+original+'/'
    intent=request.POST.get('intent','')
    try:
        binding=_binding(request);peer=_peer(deployment_id,original)
        scope={'instance':web._runtime.storage.target_instance,'deployment':deployment_id,
               'original':original,'session':binding['session_digest']}
        if request.method=='POST':
            _fields(request,('intent','confirmed'))
            if request.POST.get('confirmed')!='yes':raise ValueError('需要确认原恢复动作。')
            value=signing.loads(intent,salt=SALT)
            if (not isinstance(value,dict) or set(value)!=set(scope)|{'operation','kind','epoch','key'}
                    or any(value[k]!=v for k,v in scope.items()) or not isinstance(value['key'],str)
                    or not value['key'].startswith('compensation-') or len(value['key'])>100):
                raise ValueError('恢复确认不属于当前实例、原升级和会话。')
            found=peer.lookup(value['kind'],value['key'],value['epoch'],value['operation'],**binding)
            if found is None:
                signing.loads(intent,salt=SALT,max_age=600)
                peer.submit_action(value['kind'],value['key'],value['epoch'],value['operation'],**binding)
            return redirect(url(deployment_id,original))
        state=peer.status(**binding)
        if state is None:raise UpgradePeerError('目标尚未开放兼容代码恢复。')
        for action in state['actions']:
            action['intent']=signing.dumps(scope|{'kind':action['kind'],'epoch':state['expected_epoch'],
                'operation':state['operation']['id'] if state['operation'] else None,
                'key':'compensation-'+secrets.token_hex(24)},salt=SALT)
        return render(request,'installer/compensation.html',{'state':state,'original_id':original,
            'deployment_id':deployment_id,'back_url':back,'authority_url':'/maintenance/upgrades/'})
    except (AgentUnavailable,UpgradePeerError):
        return render(request,'installer/compensation_error.html',{'unavailable':True,'intent':intent,
            'submit_url':request.path,'back_url':url(deployment_id,original)},status=503)
    except (ValueError,KeyError,TypeError,signing.BadSignature):
        return render(request,'installer/compensation_error.html',{'back_url':url(deployment_id,original)},status=400)
