"""Compose approved fixed lifecycle engines under the durable upgrade worker.

Private deployment resolvers own storage/PG/capacity/backup observations. No
Web-selected callback, environment, image or command reaches this adapter.
Native/health failures retain the original stop/job/new-app journal for explicit
reconciliation; no automatic rollback, reinstall or child replay occurs.
"""
from dataclasses import dataclass,field

from .application_upgrades import UpgradeExecution
from .docker_service import DockerService
from .local_application import LocalApplication
from .secrets_store import DeploymentSecrets
from .upgrade_catalog import ApprovedServiceRuntimes
from .upgrade_job import UpgradeJob


@dataclass(frozen=True)
class UpgradeDeployment:
    service:DockerService
    runtime_environment:dict=field(repr=False)
    migration_environment:dict=field(repr=False)
    verify:object=field(repr=False)
    prepare:object=field(repr=False)

    def __post_init__(self):
        if not isinstance(self.service,DockerService) or not callable(self.verify) or not callable(self.prepare):
            raise ValueError('升级需要明确的原服务和可信部署资源核对器。')
        for values in (self.runtime_environment,self.migration_environment):
            if (not isinstance(values,dict) or any(not isinstance(key,str) or not key.startswith('CONVERSATIONS_')
                    or not isinstance(value,str) or any(char in value for char in '\r\n\0') for key,value in values.items())
                    or values.get('CONVERSATIONS_INSTANCE_ID')!=self.service.instance_id
                    or values.get('CONVERSATIONS_RELEASE_DIGEST')!=self.service.release.digest
                    or not values.get('CONVERSATIONS_DB_USER')):
                raise ValueError('原服务的私有环境未绑定原业务和发行物。')
        if self.runtime_environment['CONVERSATIONS_DB_USER']==self.migration_environment['CONVERSATIONS_DB_USER']:
            raise ValueError('业务用户与迁移用户不能共用数据库角色。')


class ManagedApplicationUpgrade:
    def __init__(self,catalog,resolver):
        if not isinstance(catalog,ApprovedServiceRuntimes) or not callable(resolver):
            raise ValueError('受管升级需要批准运行目录和可信原部署解析器。')
        self.catalog,self.resolver=catalog,resolver

    @staticmethod
    def _service(old,release,runtime,*,generation=None):
        return DockerService(release=release,instance_id=old.instance_id,
            deployment_id=old.deployment_id if old.deployment_id!=old.instance_id else None,
            generation_id=generation,owner_id=old.labels['siteos.conversations.owner'],image=runtime.image_id,
            control_root=old.root,network=old.network,network_id=old.network_id,loopback_port=old.loopback_port,
            python=old.python,media_root=old.media_root,temporary_root=old.temporary_root,runner=old.runner,
            extra_labels={key:value for key,value in old.labels.items() if key=='siteos.plugin.native'},
            image_contract={'bundle_digest':runtime.bundle_digest,'recipe_digest':runtime.recipe_digest})

    def execute(self,execution):
        if not isinstance(execution,UpgradeExecution) or execution.queue.catalog is not self.catalog:
            raise ValueError('原升级执行器不属于此批准运行目录。')
        execution.check()
        slot=self.resolver(execution)
        if not isinstance(slot,UpgradeDeployment):raise ValueError('原部署解析未返回可信资源合同。')
        original=execution.original;old=slot.service
        if (old.deployment_id!=original.deployment_id or old.instance_id!=original.business_instance_id
                or old.image!=original.image_id or old.release.digest!=original.release_digest
                or old.network_id!=original.network_id or old.loopback_port!=original.loopback_port):
            raise ValueError('原应用资源与认证当前版本不符。')
        old.release.revalidate();old._validate_image();old._validate_network()
        app=LocalApplication(old);observed=app.inspect(slot.runtime_environment)
        if (observed is None or observed['Id']!=original.container_id or observed['State']['Running'] is not True
                or old.health(container_id=original.container_id)!={'status':'ready',
                    'instance_id':original.business_instance_id,'release_digest':original.release_digest}):
            raise ValueError('原应用实际CID或健康身份已变化，未停止。')
        target_release,target_runtime=self.catalog.target(execution.approval)
        driver_release,driver_runtime=self.catalog.driver(execution.approval)
        target=self._service(old,target_release,target_runtime,generation=execution.row['id'])
        driver=self._service(old,driver_release,driver_runtime)
        target._validate_image();driver._validate_image();execution.check()
        environments={'runtime':{**slot.runtime_environment,'CONVERSATIONS_RELEASE_DIGEST':target_release.digest},
            'migration':{**slot.migration_environment,'CONVERSATIONS_RELEASE_DIGEST':driver_release.digest}}
        slot.verify('preflight',application_id=original.container_id,
            release_digest=original.release_digest,pg_epoch=original.pg_epoch)
        execution.begin()
        prepared=slot.prepare(execution)
        from .upgrade_backup import PreparedUpgrade
        if not isinstance(prepared,PreparedUpgrade):raise ValueError('升级准备未返回可信备份及容量持有者。')
        prepared.check(execution)
        # Preparation owns capacity admission. A rejected readonly preflight or
        # failed preparation must not leave this generation's sealed snapshot.
        execution.check()
        vault=DeploymentSecrets(execution.queue.store,execution.queue.coordinator.key)
        saved=vault.get_or_create('application-upgrade-env:'+execution.row['id'],lambda:environments)
        if saved!=environments:raise ValueError('原升级私有环境已变化，未覆盖。')
        def current():prepared.check(execution)
        def verify(phase):
            current()
            with execution.queue.store._write() as db:
                native=execution._step(db,'database');candidate=execution._step(db,'new_application')
            after=phase in ('after_native','before_start','after_start')
            values={'release_digest':target_release.digest if after else original.release_digest,
                'pg_epoch':execution.transition.to_epoch if after else original.pg_epoch}
            if phase=='before_stop':values['application_id']=original.container_id
            if native:values['job_id']=native['container_id']
            if candidate:values['application_id']=candidate['container_id']
            slot.verify(phase,**values)
        from .upgrade_steps import advance
        health=advance(execution,old=old,target=target,driver=driver,
            environments={**saved,'old_runtime':slot.runtime_environment},phase='before_stop',
            verify=verify,current=current,application_factory=LocalApplication,job_factory=UpgradeJob)
        execution.check()
        result=execution.publish(health)
        # Publication remains true if this separately durable release loses its
        # reply. The signed pending gate then offers original-result cleanup,
        # never a second native transition or an automatic rollback.
        prepared.complete(execution)
        return result
