"""Closed v2 native envelope and plans baked into the admitted source image.

No SQL, path, migration name or executable body arrives from the caller. The
metadata supports atomic B expansion and source-bound online copying. Online
execution remains gated until its preparation/recovery workflow is connected.
Legacy same-schema admission and its journal remain unchanged.
"""
import ast
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path,PurePosixPath
import re

from .release import ServiceRelease,_inventory
from .signatures import canonical
from .upgrade_contract import ReleaseTransition,parse_transition,baked_schema_fingerprint,schema_fingerprint,_settings_contract
from .online_copy_contract import OnlineCopySpec,validate_copy_steps


@dataclass(frozen=True)
class MigrationTransition:
    transition:ReleaseTransition
    plan_id:str
    plan_digest:str
    schema_version:int=2
    approval_hash:str|None=None

    def __post_init__(self):
        if (not isinstance(self.transition,ReleaseTransition) or self.transition.mode!='upgrade'
                or not isinstance(self.plan_id,str) or not re.fullmatch('[a-z0-9][a-z0-9-]{0,79}',self.plan_id)
                or not isinstance(self.plan_digest,str) or not re.fullmatch('[a-f0-9]{64}',self.plan_digest)
                or type(self.schema_version) is not int or self.schema_version not in (2,3)
                or (self.approval_hash is not None or self.transition.contract_hash!=self.plan_digest
                    if self.schema_version==2 else self.approval_hash!=self.transition.contract_hash)):
            raise ValueError('迁移转换身份或计划绑定无效。')

    def document(self):
        value={'schema_version':self.schema_version,'plan_id':self.plan_id,'plan_digest':self.plan_digest,
            'transition':json.loads(self.transition.document())}
        if self.schema_version==3:value['approval_hash']=self.approval_hash
        return canonical(value)


def parse_migration_transition(body):
    def unique(pairs):
        result={}
        for key,value in pairs:
            if key in result:raise ValueError()
            result[key]=value
        return result
    try:
        if not isinstance(body,(str,bytes)) or len(body if isinstance(body,bytes) else body.encode())>65536:
            raise ValueError()
        value=json.loads(body,object_pairs_hook=unique)
        if (not isinstance(value,dict) or type(value.get('schema_version')) is not int or value['schema_version'] not in (2,3)
                or set(value)!=({'schema_version','plan_id','plan_digest','transition'}|
                    ({'approval_hash'} if value['schema_version']==3 else set()))
                or not isinstance(value['plan_id'],str) or not re.fullmatch('[a-z0-9][a-z0-9-]{0,79}',value['plan_id'])
                or not isinstance(value['plan_digest'],str) or not re.fullmatch('[a-f0-9]{64}',value['plan_digest'])):
            raise ValueError()
        transition=parse_transition(json.dumps(value['transition']))
        return MigrationTransition(transition,value['plan_id'],value['plan_digest'],value['schema_version'],value.get('approval_hash'))
    except (ValueError,TypeError,UnicodeError,OverflowError):
        raise ValueError('迁移转换输入无效；未执行数据库操作。') from None


def _nodes(value):
    if (not isinstance(value,list) or not 1<=len(value)<=256
            or any(not isinstance(row,list) or len(row)!=2 or any(not isinstance(v,str)
                or not re.fullmatch('[A-Za-z0-9_]{1,160}',v) for v in row) for row in value)
            or value!=[list(v) for v in sorted({tuple(v) for v in value})]):
        raise ValueError('迁移图端点无效。')


def _literal_plans(root):
    body=(Path(root)/'service/migration_plans.py').read_bytes()
    if len(body)>131072:raise ValueError()
    tree=ast.parse(body)
    if (len(tree.body)!=1 or not isinstance(tree.body[0],ast.Assign)
            or len(tree.body[0].targets)!=1 or not isinstance(tree.body[0].targets[0],ast.Name)
            or tree.body[0].targets[0].id!='PLANS'):
        raise ValueError()
    plans=ast.literal_eval(tree.body[0].value)
    # A capable image can contain no data-changing plan for this release. An
    # empty literal map cannot select a native copy/migration, but must not
    # prevent an otherwise compatible A upgrade or require a fake plan.
    if not isinstance(plans,dict) or len(plans)>32:raise ValueError()
    return plans


def _bound_plan(root,*,plan_id,plan_digest,source_release,target_schema):
    try:
        if not isinstance(plan_id,str) or not re.fullmatch('[a-z0-9][a-z0-9-]{0,79}',plan_id):raise ValueError()
        root=Path(root)
        inventory,_=_inventory(root)
        plan=_literal_plans(root)[plan_id]
        base={'schema_version','kind','phase','source_release','source_schema',
            'target_schema','source_nodes','target_nodes','migration_files','source_migration_files'}
        if not isinstance(plan,dict) or type(plan.get('schema_version')) is not int:raise ValueError()
        online=plan['schema_version']==2
        if (set(plan)!=(base|{'writer_release','copies'} if online else base)
                or plan['schema_version'] not in (1,2)
                or plan['kind']!='B' or plan['phase']!=('online-copy' if online else 'expand')
                or any(not isinstance(plan[k],str) or not re.fullmatch('[a-f0-9]{64}',plan[k])
                    for k in ('source_schema','target_schema'))
                or (plan['source_schema']==plan['target_schema'])!=online
                or plan['source_release']!=source_release
                or hashlib.sha256(canonical(plan)).hexdigest()!=plan_digest
                or plan['target_schema']!=target_schema
                or baked_schema_fingerprint(root)!=plan['target_schema']):
            raise ValueError()
        _nodes(plan['source_nodes']);_nodes(plan['target_nodes'])
        if online:
            if plan['writer_release']!=source_release or plan['source_nodes']!=plan['target_nodes']:
                raise ValueError()
            validate_copy_steps(plan['copies'])
        migrations={name:digest for name,digest in inventory.items()
            if ('migrations' in PurePosixPath(name).parts or 'domain_migrations' in PurePosixPath(name).parts)
                and not name.endswith('/__init__.py')}
        historical=plan['source_migration_files']
        if (not isinstance(historical,dict) or not historical or plan['migration_files']!=migrations
                or (historical!=migrations if online else not set(historical)<set(migrations))
                or any(migrations.get(name)!=digest for name,digest in historical.items())):
            raise ValueError()
        return plan
    except (ValueError,TypeError,KeyError,OSError,SyntaxError,UnicodeError,RecursionError):
        raise ValueError('镜像迁移计划、历史校验和或目标结构合同不匹配。') from None


def declares_online_copy(release):
    """Fail closed before same-schema fast paths can bypass online preparation.

    Inspect every declared source, not only the requested predecessor: jumping
    from an unlisted writer must not turn an online reader into an A release.
    No runtime archive or database operation is performed by this metadata read.
    """
    if not isinstance(release,ServiceRelease):raise ValueError('缺少原签名发行物。')
    checked=release.revalidate()
    if 'service/migration_plans.py' not in json.loads(checked.document)['files']:return False
    return baked_requires_online(checked.root)


def baked_requires_online(root):
    """Fixed native command guard on its immutable, already admitted image."""
    if not (Path(root)/'service/migration_plans.py').exists():return False
    return any(isinstance(plan,dict) and (plan.get('phase')=='online-copy' or plan.get('schema_version')==2)
        for plan in _literal_plans(root).values())


def load_migration_plan(root,envelope):
    if not isinstance(envelope,MigrationTransition):raise ValueError('缺少封闭的迁移转换。')
    return _bound_plan(root,plan_id=envelope.plan_id,plan_digest=envelope.plan_digest,
        source_release=envelope.transition.from_release,target_schema=envelope.transition.schema_hash)


def online_copy_specs(root,envelope):
    """Derive native scopes, never accept caller-selected table or step input."""
    plan=load_migration_plan(root,envelope)
    if plan['schema_version']!=2 or plan['phase']!='online-copy':
        raise ValueError('该计划没有源内在线复制步骤。')
    t=envelope.transition
    return tuple(OnlineCopySpec(operation_id=t.request_id,installation_id=t.installation_id,
        instance_id=t.instance_id,source_release=t.from_release,target_release=t.to_release,
        source_epoch=t.from_epoch,plan_digest=envelope.plan_digest,**step) for step in plan['copies'])


def _source_pair(before,after):
    if not isinstance(before,ServiceRelease) or not isinstance(after,ServiceRelease):raise ValueError()
    source=before.revalidate();target=after.revalidate()
    if ((source.digest,source.version)!=(before.digest,before.version)
            or (target.digest,target.version)!=(after.digest,after.version)
            or tuple(map(int,target.version.split('.')))<=tuple(map(int,source.version.split('.')))):
        raise ValueError()
    return source,target


def _source_contract(source,target,plan):
    original=json.loads(source.document)['files'];current=json.loads(target.document)['files']
    historical={n:d for n,d in original.items()
        if ('migrations' in PurePosixPath(n).parts or 'domain_migrations' in PurePosixPath(n).parts)
            and not n.endswith('/__init__.py')}
    if (plan['source_schema']!=schema_fingerprint(source)
            or historical!=plan['source_migration_files']
            or original['requirements-source.txt']!=current['requirements-source.txt']
            or _settings_contract(source.root)!=_settings_contract(target.root)):
        raise ValueError()
    return plan


def select_migration_sources(before,after):
    """Exactly one signed source-specific plan; never a Web-selected plan/path."""
    try:
        source,target=_source_pair(before,after)
        candidates=[(name,value) for name,value in _literal_plans(target.root).items()
            if isinstance(value,dict) and value.get('source_release')==source.digest]
        if len(candidates)!=1:raise ValueError()
        name,value=candidates[0];digest=hashlib.sha256(canonical(value)).hexdigest()
        plan=_bound_plan(target.root,plan_id=name,plan_digest=digest,
            source_release=source.digest,target_schema=schema_fingerprint(target))
        return {'plan_id':name,'plan_digest':digest,'plan':_source_contract(source,target,plan)}
    except (ValueError,TypeError,KeyError,OSError,UnicodeError,SyntaxError):
        raise ValueError('原签名源没有唯一且兼容的目标迁移计划。') from None


def migration_envelope_for_release(release,transition):
    """Deterministic child input under the already approved Root request.

    No opaque request hash is translated into a plan hash. The journal/receipt
    keeps the original base contract; v3 independently binds its baked plan.
    Root source/runtime admission must precede construction of these jobs.
    Legacy images and A transitions without a matching plan retain v1 input.
    """
    from .release import SCHEMA_EVOLUTION_CAPABILITY
    if SCHEMA_EVOLUTION_CAPABILITY not in release.capabilities:return None
    if not isinstance(release,ServiceRelease) or not isinstance(transition,ReleaseTransition):
        raise ValueError('结构演进子任务需要原签名驱动和请求。')
    checked=release.revalidate()
    driver=transition.to_release if transition.mode=='upgrade' else transition.from_release
    if ((checked.digest,checked.version,checked.capabilities)!=(release.digest,release.version,release.capabilities)
            or SCHEMA_EVOLUTION_CAPABILITY not in checked.capabilities or checked.digest!=driver):
        raise ValueError('迁移子任务与原批准驱动不一致。')
    candidates=[(name,value) for name,value in _literal_plans(checked.root).items()
        if isinstance(value,dict) and value.get('source_release')==(
            transition.from_release if transition.mode=='upgrade' else transition.to_release)]
    if not candidates:return None
    if len(candidates)!=1:
        raise ValueError('结构变化需要唯一计划或单独的兼容代码回退合同。')
    name,value=candidates[0]
    if transition.mode=='rollback':
        plan=_bound_plan(checked.root,plan_id=name,plan_digest=hashlib.sha256(canonical(value)).hexdigest(),
            source_release=transition.to_release,target_schema=transition.schema_hash)
        if plan['schema_version']==2 and plan['phase']=='online-copy':
            # The native release receipt still requires the exact reciprocal
            # original pair. There is no reverse copy or migration downgrade.
            return None
        raise ValueError('结构变化需要单独的兼容代码回退合同。')
    result=MigrationTransition(transition,name,hashlib.sha256(canonical(value)).hexdigest(),3,transition.contract_hash)
    load_migration_plan(checked.root,result)
    return result


def verify_migration_sources(before,after,envelope):
    """Signed two-source admission, not authority or a Root catalog backend.

    A target author's source_schema claim is insufficient: compare it with the
    original verified release and its COMPLETE migration-file inventory. The
    controller must additionally bind runtimes, capabilities, current approval,
    resource state and maintenance authority before using the native envelope.
    """
    try:
        if (not isinstance(before,ServiceRelease) or not isinstance(after,ServiceRelease)
                or not isinstance(envelope,MigrationTransition)):
            raise ValueError()
        source,target=_source_pair(before,after)
        t=envelope.transition
        if ((source.digest,target.digest)!=(t.from_release,t.to_release)
                or (source.digest,source.version)!=(before.digest,before.version)
                or (target.digest,target.version)!=(after.digest,after.version)
                or tuple(map(int,target.version.split('.')))<=tuple(map(int,source.version.split('.')))):
            raise ValueError()
        plan=load_migration_plan(target.root,envelope)
        return _source_contract(source,target,plan)
    except (ValueError,TypeError,KeyError,OSError,UnicodeError):
        raise ValueError('迁移源合同与原签名发行物或兼容依赖不一致。') from None
