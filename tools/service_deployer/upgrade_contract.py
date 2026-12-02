"""Authenticated compatible-release and closed native transition contracts.

This is admission, not permission to stop, migrate or switch a deployment.
Physical PG lineage, current resources and current authority are checked again
by the worker/native command. Version strings and file counts are insufficient.
"""
import ast
from dataclasses import dataclass,asdict,fields
import hashlib
import json
from pathlib import Path,PurePosixPath
import re
import uuid

from .release import ServiceRelease,_inventory


REQUIRED_SCHEMA_FILES=frozenset(('identity/models.py','serviceauth/models.py','siteos_conversations/models.py',
    'identity/migrations/__init__.py','serviceauth/migrations/__init__.py',
    'service/domain_migrations/__init__.py','requirements-source.txt','service/settings.py'))
SCHEMA_SETTINGS=frozenset(('INSTALLED_APPS','MIGRATION_MODULES','DEFAULT_AUTO_FIELD','AUTH_USER_MODEL','DATABASE_ROUTERS'))


def _settings_contract(root):
    tree=ast.parse((root/'service/settings.py').read_text(encoding='utf-8'))
    values={key:None for key in SCHEMA_SETTINGS}
    found=set()
    for node in tree.body:
        if isinstance(node,ast.Assign):
            for target in node.targets:
                if isinstance(target,ast.Name) and target.id in SCHEMA_SETTINGS:
                    if target.id in found:raise ValueError('业务schema设置不能重复定义。')
                    found.add(target.id);values[target.id]=ast.literal_eval(node.value)
    if 'INSTALLED_APPS' not in found:raise ValueError('发行物缺少明确的业务App注册合同。')
    # Fail closed on later append/subscript/conditional/augmented mutations;
    # these cannot be certified by comparing an initial literal assignment.
    for node in ast.walk(tree):
        if isinstance(node,ast.Name) and node.id in SCHEMA_SETTINGS and isinstance(node.ctx,ast.Store):
            if not any(isinstance(statement,ast.Assign) and node in statement.targets for statement in tree.body):
                raise ValueError('业务schema设置不能动态修改。')
        if isinstance(node,(ast.Attribute,ast.Subscript)):
            value=node.value
            while isinstance(value,(ast.Attribute,ast.Subscript)):value=value.value
            if isinstance(value,ast.Name) and value.id in SCHEMA_SETTINGS:
                raise ValueError('业务schema设置不能通过成员或下标动态修改。')
    return values


def _schema_fingerprint(root,inventory):
    if not REQUIRED_SCHEMA_FILES<=set(inventory):raise ValueError('缺少完整的schema及依赖合同。')
    selected={}
    for name,digest in inventory.items():
        path=PurePosixPath(name)
        if (name=='requirements-source.txt' or 'migrations' in path.parts or 'domain_migrations' in path.parts
                or path.name in ('models.py','apps.py') or 'models' in path.parts):
            selected[name]=digest
    body={'files':selected,'settings':_settings_contract(root)}
    encoded=json.dumps(body,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
    return hashlib.sha256(b'siteos-compatible-schema-v1\0'+encoded).hexdigest()


def baked_schema_fingerprint(root):
    """Compare baked source with the admitted schema hash, not image authenticity.

    The fixed job's caller must first verify its signed runtime/image binding.
    An image does not carry the external publisher's release manifest.
    """
    try:
        root=Path(root)
        inventory,_=_inventory(root)
        return _schema_fingerprint(root,inventory)
    except (OSError,SyntaxError,TypeError,KeyError):
        raise ValueError('镜像内业务schema合同无法可靠核对。') from None


def schema_fingerprint(release):
    if not isinstance(release,ServiceRelease):raise ValueError('兼容检查需要已认证的服务发行物。')
    try:
        checked=release.revalidate()
        if (checked.digest,checked.version)!=(release.digest,release.version):
            raise ValueError('发行元信息与签名内容不一致。')
        inventory=json.loads(checked.document)['files']
        return _schema_fingerprint(checked.root,inventory)
    except (OSError,SyntaxError,TypeError,KeyError):
        raise ValueError('发行物schema合同无法可靠核对。') from None


def compatible_releases(before,after,*,mode='upgrade'):
    if (not isinstance(before,ServiceRelease) or not isinstance(after,ServiceRelease)
            or mode not in ('upgrade','rollback') or before.digest==after.digest):
        raise ValueError('版本切换要求不同的已认证发行物和明确动作。')
    left=schema_fingerprint(before);right=schema_fingerprint(after)
    previous=tuple(map(int,before.version.split('.')));target=tuple(map(int,after.version.split('.')))
    if left!=right or (target<=previous if mode=='upgrade' else target>=previous):
        raise ValueError('当前通道仅支持已核对的schema不变升级或显式兼容回退。')
    return {'from_release':before.digest,'to_release':after.digest,'from_version':before.version,
        'to_version':after.version,'schema_hash':left,'mode':mode}


def _uuid(value):
    try:return isinstance(value,str) and str(uuid.UUID(value))==value
    except (ValueError,TypeError,AttributeError):return False


@dataclass(frozen=True)
class ReleaseTransition:
    request_id:str
    installation_id:str
    instance_id:str
    from_release:str
    to_release:str
    from_epoch:int
    to_epoch:int
    schema_hash:str
    contract_hash:str
    mode:str
    reverts:str|None

    def __post_init__(self):
        if (not _uuid(self.request_id) or not _uuid(self.installation_id)
                or not isinstance(self.instance_id,str) or not re.fullmatch('[A-Za-z0-9._-]{1,100}',self.instance_id)
                or any(not isinstance(value,str) or not re.fullmatch('[a-f0-9]{64}',value)
                       for value in (self.from_release,self.to_release,self.schema_hash,self.contract_hash))
                or self.from_release==self.to_release or type(self.from_epoch) is not int or type(self.to_epoch) is not int
                or not 1<=self.from_epoch<self.to_epoch<2**63 or self.to_epoch!=self.from_epoch+1
                or self.mode not in ('upgrade','rollback')
                or (self.reverts is not None if self.mode=='upgrade' else not _uuid(self.reverts) or self.reverts==self.request_id)):
            raise ValueError('版本切换身份、精确代次或回退绑定无效。')

    def document(self):
        return json.dumps(asdict(self),sort_keys=True,separators=(',',':'),allow_nan=False).encode()


def parse_transition(body):
    def unique(pairs):
        result={}
        for key,value in pairs:
            if key in result:raise ValueError('重复的版本切换字段。')
            result[key]=value
        return result
    try:
        if not isinstance(body,(str,bytes)) or len(body if isinstance(body,bytes) else body.encode('utf-8'))>16384:
            raise ValueError()
        value=json.loads(body,object_pairs_hook=unique)
        if not isinstance(value,dict) or set(value)!={field.name for field in fields(ReleaseTransition)}:raise ValueError()
        return ReleaseTransition(**value)
    except (ValueError,TypeError,UnicodeError,OverflowError):
        raise ValueError('版本切换输入无效；未执行数据库或应用操作。') from None
