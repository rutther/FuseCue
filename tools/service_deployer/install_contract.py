"""Explicit signed release capability and private, claimed-generation input."""
import json
import re
import uuid
from .release import INSTALL_FENCE_CAPABILITY,INSTALL_RECEIPT_CAPABILITY,SUPPORTED_CAPABILITIES


CAPABILITY=INSTALL_FENCE_CAPABILITY


def uses_install_fence(release):
    checked=release.revalidate()
    capabilities=checked.capabilities
    if not isinstance(capabilities,tuple) or capabilities not in ((),*SUPPORTED_CAPABILITIES):
        raise ValueError('发行物的数据库执行能力不受当前控制器支持，未降级。')
    return CAPABILITY in capabilities


def uses_install_receipt(release):
    checked=release.revalidate()
    uses_install_fence(checked)
    return INSTALL_RECEIPT_CAPABILITY in checked.capabilities


def recovery_step_document(operation,release,action,*,initialization=None,ticket=None):
    if not uses_install_receipt(release):raise ValueError('原发行物没有签名声明数据库恢复回执接口。')
    value=json.loads(step_document(operation,release,'bootstrap'))
    if action=='observe':
        if initialization is not None or ticket is not None:raise ValueError('只读代次观察不接受初始化或恢复票据。')
        value['action']='observe'
    elif action=='review':
        value=json.loads(step_document(operation,release,'initialize',initialization))
        value['action']='review'
    elif action=='recover':
        if (not isinstance(ticket,dict) or ticket.get('operation_id')!=operation['id']
                or ticket.get('target_epoch')!=operation['epoch'] or type(ticket.get('database_epoch')) is not int
                or not 1<=ticket['database_epoch']<operation['epoch']
                or not isinstance(ticket.get('receipt'),str) or str(uuid.UUID(ticket['receipt']))!=ticket['receipt']):
            raise ValueError('原恢复票据、数据库代次或回执不一致。')
        value.update(action='recover',previous_epoch=ticket['database_epoch'],receipt=ticket['receipt'])
    else:raise ValueError('未开放的数据库恢复步骤。')
    body=json.dumps(value,sort_keys=True,ensure_ascii=False,allow_nan=False).encode()
    if len(body)>16384:raise ValueError('恢复步骤输入超出限制。')
    return body


def step_document(operation,release,action,initialization=None):
    if action not in ('bootstrap','migrate','initialize'):
        raise ValueError('安装后端不能直接调用恢复代次推进。')
    identity=str(uuid.UUID(operation['id']))
    plan=operation['plan'];epoch=operation.get('epoch')
    if (identity!=operation['id'] or plan.get('release_digest')!=release.digest
            or not isinstance(plan.get('instance_id'),str) or not re.fullmatch('[A-Za-z0-9._-]{1,100}',plan['instance_id'])
            or type(epoch) is not int or not 1<=epoch<2**63):
        raise ValueError('实际安装步骤缺少领取后的原任务、发行物或代次。')
    value={'operation_id':identity,'instance_id':plan['instance_id'],'release_digest':release.digest,
           'action':action,'epoch':epoch}
    if action=='initialize':
        if (not isinstance(initialization,dict) or set(initialization)!={'username','password','workspace_name','workspace_slug'}
                or any(not isinstance(item,str) for item in initialization.values())):
            raise ValueError('私有初始化输入无效。')
        value['initialization']=initialization
    elif initialization is not None:raise ValueError('非初始化步骤不能携带账号秘密。')
    body=json.dumps(value,sort_keys=True,ensure_ascii=False,allow_nan=False).encode()
    if len(body)>16384:raise ValueError('安装步骤输入超出限制。')
    return body
