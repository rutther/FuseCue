"""Operation-bound encrypted environment snapshots, never public RPC values."""
import json
import re
import secrets
import uuid


def _document(operation_id,phase,values):
    if (str(uuid.UUID(operation_id))!=operation_id or phase not in ('common','runtime','migration')
            or not isinstance(values,dict) or len(values)>128
            or any(not isinstance(key,str) or not re.fullmatch('CONVERSATIONS_[A-Z0-9_]+',key)
                   or not isinstance(value,str) or any(char in value for char in '\r\n\0') for key,value in values.items())):
        raise ValueError('原安装环境格式无效。')
    body=json.dumps(values,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()
    if len(body)>24576:raise ValueError('原安装环境超出安全存储限制。')
    return 'environment:'+operation_id+':'+phase,body


def freeze_environment(vault,operation_id,phase,values):
    label,body=_document(operation_id,phase,values)
    saved=vault.get_or_create(label,lambda:{'values':dict(values)})
    if set(saved)!={'values'} or not secrets.compare_digest(_document(operation_id,phase,saved['values'])[1],body):
        raise ValueError('环境与原安装快照不一致，未覆盖或静默更换配置。')


def check_environment(vault,operation_id,phase,values):
    _,body=_document(operation_id,phase,values);saved=load_environment(vault,operation_id,phase)
    if not secrets.compare_digest(_document(operation_id,phase,saved)[1],body):
        raise ValueError('当前配置与原安装环境不一致。')


def load_environment(vault,operation_id,phase):
    """Deployment-private read; never copy values to public inspection metadata."""
    label,_=_document(operation_id,phase,{})
    saved=vault.get(label)
    if saved is None:raise ValueError('没有可验证的原环境快照，不会补造历史记录。')
    if set(saved)!={'values'}:raise ValueError('原安装环境快照结构无效。')
    _document(operation_id,phase,saved['values'])
    return dict(saved['values'])
