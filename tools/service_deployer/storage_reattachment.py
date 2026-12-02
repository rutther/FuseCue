"""Closed Root-authenticated historical/live storage bindings.

This module verifies records, not physical continuity or permission to commit
them. A Root-leased census/approval producer must establish those separately.
No producer, persistence adapter or runtime admission is enabled here yet.
Discovery always returns the current identity; old plans stay immutable.
"""
from dataclasses import dataclass
import hashlib
import hmac
import json
from pathlib import PurePosixPath
import re
import uuid

from .signatures import canonical

DOMAIN=b'siteos-storage-reattachment-v1\0'
_OWNERS=frozenset(('installation','upgrade','restore','backup','policy'))
_ROLES=frozenset(('program','database','postgres','media','temporary','backup','control',
    'ledger','service-control','source','archive','authentication','recovery','capacity'))
_BINDING={'owner_kind','owner_id','contract_hash','role','target','path','historical','actual'}
_RECORD={'schema_version','id','deployment_id','installation_guard','current_boot','mount_namespace',
    'bindings','census_digest','approval_digest','predecessor_digest','created_at'}


def _digest(value):return isinstance(value,str) and re.fullmatch('[a-f0-9]{64}',value) is not None


def _uuid(value):
    try:return isinstance(value,str) and str(uuid.UUID(value))==value
    except (ValueError,TypeError,AttributeError):return False


def _identity(value):
    return (isinstance(value,dict) and set(value)=={'device','inode','mount_id'}
        and type(value['device']) is int and value['device']>=0
        and type(value['inode']) is int and value['inode']>0
        and isinstance(value['mount_id'],str) and re.fullmatch('h2:[a-f0-9]{64}',value['mount_id']) is not None)


def _binding(value):
    if (not isinstance(value,dict) or set(value)!=_BINDING or value['owner_kind'] not in _OWNERS
            or value['role'] not in _ROLES or not _digest(value['contract_hash'])
            or not isinstance(value['owner_id'],str) or not re.fullmatch('[A-Za-z0-9._-]{1,120}',value['owner_id'])
            or not isinstance(value['target'],str) or not re.fullmatch('[A-Za-z0-9_-]{1,80}',value['target'])
            or not isinstance(value['path'],str) or len(value['path'])>4096 or '\0' in value['path']):
        raise ValueError('存储接续绑定字段无效。')
    path=PurePosixPath(value['path'])
    if path.anchor!='/' or '..' in path.parts or str(path)!=value['path']:
        raise ValueError('存储接续不是精确的目标路径。')
    before,after=value['historical'],value['actual']
    if (not _identity(before) or not _identity(after)
            or (before['device'],before['inode'])!=(after['device'],after['inode'])):
        raise ValueError('接续不能代替磁盘迁移或采纳不同目录。')
    return canonical(value)


@dataclass(frozen=True)
class AuthenticatedReattachment:
    """Verified closed document only; never a boolean reboot bypass."""
    digest:str
    _bindings:frozenset

    def matches(self,*,owner_kind,owner_id,contract_hash,role,target,path,historical,actual):
        try:
            return _binding({'owner_kind':owner_kind,'owner_id':owner_id,'contract_hash':contract_hash,
                'role':role,'target':target,'path':path,'historical':historical,'actual':actual}) in self._bindings
        except (ValueError,TypeError,KeyError):return False


def verify_reattachment(document,authentication,key,*,deployment_id,installation_guard,boot_id,mount_namespace):
    """Verify exact scope, immutable original-input anchor and CURRENT boot.

    The caller obtains expected scope from authenticated original records and
    actual host observations, never browser-provided expected values. A record
    from another boot/namespace or another original deployment remains stale.
    """
    def unique(pairs):
        result={}
        for name,value in pairs:
            if name in result:raise ValueError()
            result[name]=value
        return result
    try:
        if (not isinstance(document,bytes) or not 1<=len(document)<=1024**2
                or not isinstance(key,bytes) or len(key)<32 or not _digest(authentication)
                or not hmac.compare_digest(authentication,hmac.digest(key,DOMAIN+document,'sha256').hex())):
            raise ValueError()
        value=json.loads(document,object_pairs_hook=unique)
        if (not isinstance(value,dict) or set(value)!=_RECORD or canonical(value)!=document
                or type(value['schema_version']) is not int or value['schema_version']!=1
                or not _uuid(value['id']) or not _uuid(value['current_boot'])
                or not isinstance(value['deployment_id'],str) or not re.fullmatch('[A-Za-z0-9._-]{1,100}',value['deployment_id'])
                or not all(_digest(value[k]) for k in ('installation_guard','census_digest','approval_digest'))
                or value['predecessor_digest'] is not None and not _digest(value['predecessor_digest'])
                or type(value['mount_namespace']) is not int or value['mount_namespace']<=0
                or type(value['created_at']) is not int or not 0<value['created_at']<2**53
                or (value['deployment_id'],value['installation_guard'],value['current_boot'],value['mount_namespace'])
                    !=(deployment_id,installation_guard,boot_id,mount_namespace)
                or type(mount_namespace) is not int
                or not isinstance(value['bindings'],list) or not 1<=len(value['bindings'])<=1024):
            raise ValueError()
        bindings=[_binding(row) for row in value['bindings']]
        owners=[canonical({key:row[key] for key in ('owner_kind','owner_id','contract_hash','role','target','path')})
            for row in value['bindings']]
        if len(set(owners))!=len(owners):raise ValueError()
        return AuthenticatedReattachment(hashlib.sha256(document).hexdigest(),frozenset(bindings))
    except (ValueError,TypeError,KeyError,UnicodeError,OverflowError):
        raise ValueError('存储接续记录未认证或不属于当前启动与原部署；未采纳旧身份。') from None
