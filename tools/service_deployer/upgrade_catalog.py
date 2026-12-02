"""Approved signed source/runtime pairs; never accepts Web paths or image tags.

The private configuration loader supplies signature-verified release objects.
Metadata/catalog reads do not rehash large archives. The worker must call
revalidate before stopping an application, then inspect the actual image too.
"""
from dataclasses import asdict,dataclass,fields
import hashlib
import json
import re

from .release import ServiceRelease,COMPATIBLE_UPGRADE_CAPABILITY,CHANNEL_SWITCH_MAINTENANCE_CAPABILITY,SCHEMA_EVOLUTION_CAPABILITY
from .runtime_release import RuntimeRelease,_fields
from .signatures import canonical
from .upgrade_contract import compatible_releases,schema_fingerprint


def _digest(value):return isinstance(value,str) and re.fullmatch('[a-f0-9]{64}',value) is not None


@dataclass(frozen=True)
class UpgradeApproval:
    from_release:str
    to_release:str
    from_runtime:str
    to_runtime:str
    from_image:str
    to_image:str
    schema_hash:str
    mode:str

    def __post_init__(self):
        if (not all(_digest(value) for value in (self.from_release,self.to_release,self.from_runtime,
                self.to_runtime,self.schema_hash)) or self.from_release==self.to_release
                or any(not isinstance(value,str) or not re.fullmatch('sha256:[a-f0-9]{64}',value)
                    for value in (self.from_image,self.to_image))
                or self.from_image==self.to_image or self.mode not in ('upgrade','rollback')):
            raise ValueError('批准升级的发行物、运行镜像或动作无效。')

    def document(self):return canonical(asdict(self))


@dataclass(frozen=True)
class MigrationUpgradeApproval(UpgradeApproval):
    plan_id:str
    plan_digest:str
    source_schema_hash:str
    schema_version:int=2

    def __post_init__(self):
        super().__post_init__()
        if (self.mode!='upgrade' or type(self.schema_version) is not int or self.schema_version!=2
                or not isinstance(self.plan_id,str) or not re.fullmatch('[a-z0-9][a-z0-9-]{0,79}',self.plan_id)
                or not _digest(self.plan_digest) or not _digest(self.source_schema_hash)
                or self.source_schema_hash==self.schema_hash):
            raise ValueError('结构升级批准缺少封闭的源图、计划或版本绑定。')


def parse_approval(body):
    def unique(pairs):
        result={}
        for key,value in pairs:
            if key in result:raise ValueError('Duplicate approval field')
            result[key]=value
        return result
    try:
        if not isinstance(body,(bytes,str)) or len(body)>8192:raise ValueError()
        value=json.loads(body,object_pairs_hook=unique)
        if not isinstance(value,dict):raise ValueError()
        if set(value)=={field.name for field in fields(UpgradeApproval)}:return UpgradeApproval(**value)
        if set(value)=={field.name for field in fields(MigrationUpgradeApproval)}:return MigrationUpgradeApproval(**value)
        raise ValueError()
    except (ValueError,TypeError,UnicodeError):
        raise ValueError('版本批准合同无效；未运行管理操作。') from None


class ApprovedServiceRuntimes:
    def __init__(self,releases,runtimes):
        if (not isinstance(releases,dict) or not isinstance(runtimes,dict) or not 1<=len(runtimes)<=32
                or not set(runtimes)<=set(releases)):
            raise ValueError('运行发行物必须来自私有批准的签名源目录。')
        self.releases=dict(releases);self.runtimes=dict(runtimes);self._schemas={}
        for digest in self.runtimes:
            release,runtime=self._pair(digest)
            self._schemas[digest]=schema_fingerprint(release)

    def _pair(self,digest):
        release=self.releases.get(digest);runtime=self.runtimes.get(digest)
        if not isinstance(release,ServiceRelease) or not isinstance(runtime,RuntimeRelease):
            raise ValueError('此发行物没有完整批准的源和运行包。')
        try:
            source_metadata=json.loads(release.document)
            metadata=json.loads(runtime.document);_fields(metadata)
            if (source_metadata['version']!=release.version or source_metadata['required_bytes']!=release.required_bytes
                    or tuple(source_metadata.get('capabilities',()))!=release.capabilities
                    or hashlib.sha256(release.document).hexdigest()!=release.digest
                    or runtime.source_digest!=digest or release.digest!=digest or runtime.version!=release.version
                    or canonical(metadata)!=runtime.document or hashlib.sha256(runtime.document).hexdigest()!=runtime.digest
                    or any(metadata[key]!=getattr(runtime,key) for key in ('image_id','version','source_digest',
                        'bundle_digest','recipe_digest','archive_bytes','archive_sha256'))):
                raise ValueError()
        except (ValueError,KeyError,TypeError,UnicodeError):
            raise ValueError('批准运行包与其原签名源、镜像或清单不匹配。') from None
        return release,runtime

    def approve(self,current_release,current_image,target_release,*,mode='upgrade'):
        before,old=self._pair(current_release);after,new=self._pair(target_release)
        if current_image!=old.image_id:raise ValueError('当前应用镜像不是该已批准源的原运行包。')
        from .migration_plan import declares_online_copy
        if declares_online_copy(after if mode=='upgrade' else before):
            raise ValueError('在线复制发行物尚需完整的准备、授权和恢复流程，不能作为普通升级执行。')
        if self._schemas[current_release]!=self._schemas[target_release]:
            if (mode!='upgrade' or SCHEMA_EVOLUTION_CAPABILITY not in after.capabilities
                    or CHANNEL_SWITCH_MAINTENANCE_CAPABILITY not in before.capabilities):
                raise ValueError('结构变化需要明确演进能力和原业务维护门禁。')
            from .migration_plan import select_migration_sources
            selected=select_migration_sources(before,after);plan=selected['plan']
            return MigrationUpgradeApproval(before.digest,after.digest,old.digest,new.digest,old.image_id,new.image_id,
                plan['target_schema'],mode,selected['plan_id'],selected['plan_digest'],plan['source_schema'])
        compatibility=compatible_releases(before,after,mode=mode)
        driver=after if mode=='upgrade' else before
        if COMPATIBLE_UPGRADE_CAPABILITY not in driver.capabilities:
            raise ValueError('原批准驱动没有显式签名声明版本切换能力。')
        return UpgradeApproval(before.digest,after.digest,old.digest,new.digest,old.image_id,new.image_id,
            compatibility['schema_hash'],mode)

    def available(self,current_release,current_image,*,mode='upgrade'):
        before,old=self._pair(current_release)
        if current_image!=old.image_id or mode not in ('upgrade','rollback'):
            raise ValueError('当前版本或动作不匹配批准目录。')
        result=[];current=tuple(map(int,before.version.split('.')))
        for digest in self.runtimes:
            after,runtime=self._pair(digest);target=tuple(map(int,after.version.split('.')))
            driver=after if mode=='upgrade' else before
            from .migration_plan import declares_online_copy
            try:
                if declares_online_copy(driver):continue
            except (ValueError,OSError,SyntaxError):continue
            if (digest!=current_release and self._schemas[digest]==self._schemas[current_release]
                    and (target>current if mode=='upgrade' else target<current)
                    and COMPATIBLE_UPGRADE_CAPABILITY in driver.capabilities):
                result.append({'release_digest':digest,'version':after.version,'image_id':runtime.image_id,'mode':mode})
            elif (digest!=current_release and mode=='upgrade' and target>current
                    and SCHEMA_EVOLUTION_CAPABILITY in after.capabilities):
                try:self.approve(current_release,current_image,digest,mode=mode)
                except ValueError:continue
                result.append({'release_digest':digest,'version':after.version,'image_id':runtime.image_id,'mode':mode})
        return sorted(result,key=lambda row:tuple(map(int,row['version'].split('.'))),reverse=True)

    def revalidate(self,approval):
        if not isinstance(approval,UpgradeApproval):raise ValueError('缺少原批准版本合同。')
        current=self.approve(approval.from_release,approval.from_image,approval.to_release,mode=approval.mode)
        if current!=approval:raise ValueError('批准的原版本合同已变化。')
        for digest in (approval.from_release,approval.to_release):self._pair(digest)[1].revalidate()
        return current

    def driver(self,approval):
        if not isinstance(approval,UpgradeApproval):raise ValueError('缺少原版本批准。')
        return self._pair(approval.to_release if approval.mode=='upgrade' else approval.from_release)

    def target(self,approval):
        if not isinstance(approval,UpgradeApproval):raise ValueError('缺少原版本批准。')
        return self._pair(approval.to_release)


class BoundedMaintenanceRuntimes(ApprovedServiceRuntimes):
    """V1 private opt-in for exact, schema-compatible forward version pairs.

    Recovery of an existing task keeps its original journal/approval; this
    policy never permits a new rollback or a general schema evolution job.
    """
    def __init__(self,catalog,policy):
        if (not isinstance(catalog,ApprovedServiceRuntimes) or not isinstance(policy,dict)
                or set(policy)!={'kind','pairs'} or policy['kind']!='bounded-maintenance-v1'
                or not isinstance(policy['pairs'],list) or not 1<=len(policy['pairs'])<=32):
            raise ValueError('V1升级必须明确批准有限的版本组合。')
        super().__init__(catalog.releases,catalog.runtimes)
        approved=set()
        for row in policy['pairs']:
            if (not isinstance(row,dict) or set(row)!={'source','target'}
                    or not _digest(row['source']) or not _digest(row['target'])):
                raise ValueError('V1版本组合必须绑定源与目标摘要。')
            pair=(row['source'],row['target'])
            if pair in approved:raise ValueError('V1版本组合不能重复。')
            before,old=self._pair(pair[0]);after,_=self._pair(pair[1])
            approval=super().approve(pair[0],old.image_id,pair[1])
            if (type(approval) is not UpgradeApproval
                    or tuple(map(int,after.version.split('.'))) <= tuple(map(int,before.version.split('.')))):
                raise ValueError('V1入口只开放批准的同结构前向维护升级。')
            approved.add(pair)
        self.approved_pairs=frozenset(approved)

    def approve(self,current_release,current_image,target_release,*,mode='upgrade'):
        if mode!='upgrade' or (current_release,target_release) not in self.approved_pairs:
            raise ValueError('此版本组合不属于V1批准维护范围。')
        return super().approve(current_release,current_image,target_release,mode=mode)

    def available(self,current_release,current_image,*,mode='upgrade'):
        return [row for row in super().available(current_release,current_image,mode=mode)
                if mode=='upgrade' and (current_release,row['release_digest']) in self.approved_pairs]
