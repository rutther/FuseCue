"""Closed native state proof. Validation is not continuation authorization.

Only a trusted fixed PG probe can produce these facts. A missing observation,
failed command or nonzero exit is unknown, never evidence of non-commit.
"""
import hashlib
import re

from .upgrade_contract import ReleaseTransition


def parse_transition_state(transition,value):
    if not isinstance(transition,ReleaseTransition):raise ValueError('原生观察需要原封闭转换合同。')
    identity={'request_id':transition.request_id,'installation_id':transition.installation_id,
        'instance_id':transition.instance_id,'fingerprint':hashlib.sha256(transition.document()).hexdigest()}
    fields=set(identity)|{'schema_version','schema_hash','initialization_fingerprint','outcome',
        'release_digest','epoch','transition'}
    if (not isinstance(value,dict) or set(value)!=fields or type(value['schema_version']) is not int
            or value['schema_version']!=1 or type(value['epoch']) is not int
            or value['outcome'] not in ('committed','not_committed')
            or value['schema_hash']!=transition.schema_hash
            or not isinstance(value['initialization_fingerprint'],str)
            or re.fullmatch('[a-f0-9]{64}',value['initialization_fingerprint']) is None
            or any(value[key]!=expected for key,expected in identity.items())):
        raise ValueError('原生观察没有明确绑定原请求、schema与输入指纹。')
    committed=value['outcome']=='committed'
    release,epoch=(transition.to_release,transition.to_epoch) if committed else (transition.from_release,transition.from_epoch)
    if (value['release_digest'],value['epoch'])!=(release,epoch):
        raise ValueError('原生观察没有绑定对应的转换前后版本和代次。')
    receipt=value['transition']
    if committed:
        expected={**identity,'release_digest':release,'epoch':epoch,'replayed':True}
        if (not isinstance(receipt,dict) or set(receipt)!=set(expected)
                or type(receipt['epoch']) is not int or receipt['replayed'] is not True
                or any(receipt[key]!=item for key,item in expected.items())):
            raise ValueError('已提交观察缺少本次原生转换的精确回执。')
    elif receipt is not None:raise ValueError('未提交观察不能夹带已提交回执。')
    return {**value,'transition':dict(receipt) if receipt is not None else None}
