"""Managed PG + isolated provisioning + persistent service, deployment side only.

No Docker socket is exposed to the web service. The first adapter uses an
instance-owned PG network namespace; proxy/egress and recovery are separate
lifecycle work, and are not inferred from a successful initial installation.
"""
import hashlib
import base64
import hmac
import json
import os
from pathlib import Path
import secrets
import subprocess
import urllib.request
from .docker_pg import DockerPostgres
from .docker_service import DockerService
from .postgres_credentials import postgres_credentials
from .storage import _checked_directory, prepare_temporary_directory
from .docker_network import DockerNetwork
from .network_policy import validate_policy, service_environment as network_environment
from .oidc_keys import new_oidc_key
from .install_contract import uses_install_fence,uses_install_receipt,step_document,recovery_step_document
from .execution_resources import intent,observed,directory_identity
from .environment_snapshot import freeze_environment


class ManagedServiceBackend:
    def __init__(self, *, storage, vault, control_root, postgres_image, service_image,
                 postgres_uid, postgres_gid, service_environment, initialization,
                 python='/usr/local/bin/python', extra_labels=None, register_resource=None,
                 runner=subprocess.run, image_contract=None, network_policy=None):
        self.storage, self.vault = storage, vault
        self.control_root = _checked_directory(Path(control_root))
        self.images = (postgres_image, service_image)
        self.pg_identity = (postgres_uid, postgres_gid)
        self.environment, self.initialization = dict(service_environment), dict(initialization)
        if any(not key.startswith('CONVERSATIONS_') or key.startswith('CONVERSATIONS_DB_') for key in self.environment):
            raise ValueError('受管服务环境不能继承数据库管理员配置。')
        self.python, self.extra_labels = python, extra_labels or {}
        self.register_resource, self.runner = register_resource or (lambda *_: None), runner
        if image_contract is not None and (not isinstance(image_contract, dict)
                or set(image_contract) != {'bundle_digest', 'recipe_digest'}
                or any(not isinstance(value, str) or len(value) != 64 or set(value) - set('0123456789abcdef') for value in image_contract.values())):
            raise ValueError('受管运行镜像合同无效。')
        self.image_contract = dict(image_contract) if image_contract is not None else None
        self.network_policy=validate_policy(network_policy) if network_policy is not None else None
        if self.network_policy is not None and set(self.environment)&set(network_environment(self.network_policy)):
            raise ValueError('业务访问配置由网络策略统一定义，不能重复覆盖。')
        self.database = self.service = None
        self.network=None
        self.execution=None
        self._resume_started_database=False
        self._resume_started_service=False

    def bind_execution(self,context):
        self.execution=context

    def supports_resume(self,release):
        return uses_install_receipt(release)

    @staticmethod
    def _management_json(result):
        if (not isinstance(getattr(result,'stdout',None),bytes) or len(result.stdout)>32768):
            raise ValueError('恢复核对响应无效或超出限制。')
        try:value=json.loads(result.stdout)
        except (ValueError,UnicodeError):raise ValueError('恢复核对响应格式无效。') from None
        if not isinstance(value,dict):raise ValueError('恢复核对响应无效。')
        return value

    def resume_provision(self,operation,release,ticket):
        if not self.supports_resume(release):raise ValueError('原发行物没有签名声明恢复核对接口，未降级重跑。')
        recover=recovery_step_document(operation,release,'recover',ticket=ticket)
        from .recovery_resources import load_recovery_components
        snapshot,components=load_recovery_components(self,operation,release)
        self.database,self.service=components['database'],components['service']
        self.service.execution=self.execution
        common,self.runtime_environment,self.migration_environment=components['environments']
        self.media_directory=self.service.media_root
        self.network=components.get('network')
        self._resume_started_database=snapshot['database']['container']['status']=='exited'
        self.database.start_existing(snapshot['database']['container']['id'])
        marker_key=hmac.digest(self.vault.key,('managed-provision:'+operation['plan']['instance_id']).encode(),'sha256')
        payload={'mode':'inspect','operation_id':operation['id'],'instance_id':operation['plan']['instance_id'],
                 'admin_password':components['installation']['postgres_password'],'marker_key':marker_key.hex(),'values':components['values']}
        catalog=self._management_json(self.service.run_management(('provision_database',),common,input=json.dumps(payload).encode()))
        inspected=catalog.get('inspection',{})
        if (catalog.get('status')!='inspected' or inspected.get('ownership')!='owned'
                or inspected.get('database')!=components['values']['database'] or inspected.get('quiescent') is not True
                or inspected.get('sessions')!=[] or inspected.get('provision_lock_available') is not True):
            raise ValueError('原数据库或角色未核对通过，未准备新库或继续SQL。')
        result=self._management_json(self.service.run_management(('install_step',),self.migration_environment,input=recover))
        identity={'operation_id':operation['id'],'instance_id':operation['plan']['instance_id'],'release_digest':release.digest}
        if (any(result.get(key)!=value for key,value in identity.items()) or result.get('status')!='completed'
                or result.get('action')!='recover' or result.get('epoch')!=operation['epoch']
                or result.get('recovery')!={'epoch':operation['epoch'],'receipt':ticket['receipt'],'replayed':True}):
            raise ValueError('数据库未返回原恢复回执的已提交结果，未进入迁移。')
        review=self._management_json(self.service.run_management(('install_step',),self.migration_environment,
            input=recovery_step_document(operation,release,'review',initialization=self.initialization)))
        detail=review.get('review',{})
        if (any(review.get(key)!=value for key,value in identity.items()) or review.get('status')!='completed'
                or review.get('action')!='review' or review.get('epoch')!=operation['epoch']
                or detail.get('epoch')!=operation['epoch'] or not isinstance(detail.get('migrations_complete'),bool)
                or detail.get('initialization',{}).get('state') not in ('not_initialized','initialized')):
            raise ValueError('原迁移或初始化身份核对未通过，未继续SQL。')

    def cleanup_failed_resume(self):
        # Restore only resources this attempt started. An engine already
        # running before inspection must not be stopped on a catalog failure.
        if self.service is not None and self._resume_started_service:self.service.stop()
        if self.database is not None and self._resume_started_database:self.database.stop()

    def build_environments(self,operation,release,installation,values,database_name):
        common={**self.environment,**(network_environment(self.network_policy) if self.network_policy else {}),
            'CONVERSATIONS_SECRET_KEY':installation['secret_key'],'CONVERSATIONS_HEALTH_TOKEN':installation['health_token'],
            'CONVERSATIONS_DB_HOST':database_name if self.network_policy else '127.0.0.1',
            'CONVERSATIONS_DB_PORT':'5432','CONVERSATIONS_DB_NAME':values['database'],
            'CONVERSATIONS_INSTANCE_ID':operation['plan']['instance_id'],'CONVERSATIONS_RELEASE_DIGEST':release.digest,
            'CONVERSATIONS_MEDIA_ROOT':'/var/lib/conversations/media'}
        if 'temporary' in operation['plan'].get('storage', {}):
            common['CONVERSATIONS_TEMP_ROOT'] = '/var/lib/conversations/temporary'
        if installation.get('oidc_signing_key'):
            common['CONVERSATIONS_OIDC_SIGNING_KEY_B64']=base64.b64encode(installation['oidc_signing_key'].encode()).decode('ascii')
        return (common,{**common,'CONVERSATIONS_DB_USER':values['runtime'],'CONVERSATIONS_DB_PASSWORD':values['runtime_password']},
                {**common,'CONVERSATIONS_DB_USER':values['migrator'],'CONVERSATIONS_DB_PASSWORD':values['migrator_password']})

    def provision(self, operation, release):
        fenced=uses_install_fence(release)
        if fenced:step_document(operation,release,'bootstrap')
        plan = operation['plan']
        if plan.get('database_mode') != 'managed' or plan['instance_id'] != self.storage.target_instance:
            raise ValueError('受管安装目标不匹配。')
        targets = plan.get('storage', {})
        if set(targets) not in ({'program', 'database', 'media', 'backup'},
                               {'program', 'database', 'media', 'temporary', 'backup'}):
            raise ValueError('受管安装必须选择程序、数据库、附件和备份存储。')
        for target in set(targets.values()):
            row = self.storage.discover(target)
            if plan.get('storage_identity', {}).get(target) != {'device': row.device, 'inode': row.inode, 'mount_id': row.mount_id}:
                raise ValueError('安装存储与保存计划不一致。')
        instance = plan['instance_id']
        installation = self.vault.get('managed:' + instance)
        # Key generation can be slow on an isolated VM. Do it outside the vault
        # transaction; only the single winning installation record is retained.
        prepared_oidc_key = new_oidc_key() if installation is None else None
        installation = self.vault.get_or_create('managed:' + instance, lambda: {
            'operation_id': operation['id'], 'owner_id': secrets.token_hex(32),
            'postgres_password': secrets.token_urlsafe(40), 'secret_key': secrets.token_urlsafe(48),
            'health_token': secrets.token_urlsafe(48),
            'oidc_signing_key': prepared_oidc_key,
            **({'network_policy':self.network_policy} if self.network_policy is not None else {})})
        if installation['operation_id'] != operation['id']:
            raise ValueError('实例已属于另一安装操作，必须走恢复或升级流程。')
        if installation.get('network_policy')!=self.network_policy:
            raise ValueError('已有实例的网络配置不同，必须执行明确迁移，不会静默更改。')
        network_options={}
        if self.network_policy is not None:
            self.network=DockerNetwork(instance_id=instance,owner_id=installation['owner_id'],runner=self.runner)
            network_record=intent(self.execution,'network',self.network.name,{'name':self.network.name,'owner_id':installation['owner_id']})
            label='network:'+instance
            binding=self.vault.get(label)
            if binding is None:
                # Docker commands run outside the encrypted-state transaction.
                prepared=self.network.ensure()
                binding=self.vault.get_or_create(label,lambda:prepared)
            if binding.get('name')!=self.network.name:
                raise ValueError('已保存的服务网络不属于当前实例。')
            self.network.validate(binding.get('id'))
            observed(network_record,{'id':binding['id']})
            network_options={'network':self.network.name,'network_id':binding['id']}
        marker_key = hmac.digest(self.vault.key, ('managed-provision:' + instance).encode(), 'sha256')
        parent = self.vault
        class ScopedVault:
            key = marker_key
            def get_or_create(self, label, factory):
                return parent.get_or_create(label, factory)
        values = postgres_credentials(ScopedVault(), 'managed', operation['id'], instance)
        self.database = DockerPostgres(root=self.storage.roots[targets['database']], instance_id=instance,
                owner_id=installation['owner_id'], image=self.images[0], uid=self.pg_identity[0], gid=self.pg_identity[1],
                password=installation['postgres_password'], expected_root_identity=plan['storage_identity'][targets['database']],
                extra_labels=self.extra_labels, runner=self.runner, **network_options)
        common,self.runtime_environment,self.migration_environment=self.build_environments(operation,release,installation,values,self.database.name)
        for phase,environment in (('common',common),('runtime',self.runtime_environment),('migration',self.migration_environment)):
            freeze_environment(self.vault,operation['id'],phase,environment)
        pg_record=intent(self.execution,'container',self.database.name,{'role':'postgres','name':self.database.name,
            'image':self.database.image,'owner_id':installation['owner_id'],'command':[],'action':None})
        directory_record=intent(self.execution,'directory','directory-postgres',{'role':'postgres','target':targets['database'],'relative':self.database.name})
        self.register_resource(self.database.name, self.database.image)
        self.database.ensure()
        if self.execution is not None:
            observed(pg_record,{'id':self.database.status()['container_id']})
            observed(directory_record,directory_identity(self.database.directory))
        service_control = self.control_root / ('service-' + hashlib.sha256(instance.encode()).hexdigest()[:24])
        control_record=intent(self.execution,'directory','directory-control',{'role':'control','target':'control','relative':service_control.name})
        service_control.mkdir(mode=0o700, exist_ok=True)
        if self.execution is not None:observed(control_record,directory_identity(service_control))
        media_record=intent(self.execution,'directory','directory-media',{'role':'media','target':targets['media'],
            'relative':'siteos-cv-media-'+hashlib.sha256(instance.encode()).hexdigest()[:24]})
        self.media_directory = self._prepare_media_directory(operation, installation['owner_id'])
        if self.execution is not None:observed(media_record,directory_identity(self.media_directory.parent))
        temporary = None
        if 'temporary' in targets:
            temporary_record = intent(self.execution, 'directory', 'directory-temporary', {
                'role': 'temporary', 'target': targets['temporary'],
                'relative': 'siteos-cv-temporary-' + hashlib.sha256(instance.encode()).hexdigest()[:24]})
            temporary = prepare_temporary_directory(self.storage, operation, installation['owner_id'], uid=10001, gid=10001)
            if self.execution is not None:
                observed(temporary_record, directory_identity(temporary.parent))
        service_network=network_options.get('network','container:'+self.database.name)
        self.service = DockerService(release=release, instance_id=instance, owner_id=installation['owner_id'],
            image=self.images[1], control_root=service_control, network=service_network,
            python=self.python, extra_labels=self.extra_labels, register_resource=self.register_resource, runner=self.runner,
            media_root=self.media_directory, image_contract=self.image_contract,
            execution=self.execution, temporary_root=temporary,
            **({'network_id':network_options['network_id'],'loopback_port':self.network_policy['port']} if self.network_policy else {}))
        payload = {'operation_id': operation['id'], 'instance_id': instance, 'admin_password': installation['postgres_password'],
                   'marker_key': marker_key.hex(), 'values': values}
        self.service.run_management(('provision_database',), common, input=json.dumps(payload).encode())
        self.service.run_management(('check_install_target',), self.migration_environment)
        if fenced:
            self.service.run_management(('install_step',),self.migration_environment,
                input=step_document(operation,release,'bootstrap'))

    def _prepare_media_directory(self, operation, owner_id):
        target = operation['plan']['storage']['media']
        snapshot = self.storage.discover(target)
        if operation['plan']['storage_identity'][target] != {'device': snapshot.device, 'inode': snapshot.inode, 'mount_id': snapshot.mount_id}:
            raise ValueError('附件存储根已变化。')
        instance = operation['plan']['instance_id']
        directory = self.storage.roots[target] / ('siteos-cv-media-' + hashlib.sha256(instance.encode()).hexdigest()[:24])
        marker = {'instance_id': instance, 'owner_id': owner_id}
        if directory.exists():
            _checked_directory(directory)
            path = directory / 'owner.json'
            if path.is_symlink() or not path.is_file() or json.loads(path.read_text()) != marker:
                raise ValueError('附件目录不属于当前部署。')
            return _checked_directory(directory / 'data')
        directory.mkdir(mode=0o755)
        descriptor = os.open(directory / 'owner.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, 'w') as stream:
            json.dump(marker, stream)
            stream.flush()
            os.fsync(stream.fileno())
        data = directory / 'data'
        data.mkdir(mode=0o700)
        if hasattr(os, 'chown'):
            os.chown(data, 10001, 10001)
        return data

    def migrate(self, operation, release):
        if uses_install_fence(release):
            self.service.run_management(('install_step',),self.migration_environment,input=step_document(operation,release,'migrate'))
        else:self.service.run_management(('migrate', '--noinput'), self.migration_environment)

    def initialize(self, operation, release):
        if uses_install_fence(release):
            self.service.run_management(('install_step',),self.migration_environment,
                input=step_document(operation,release,'initialize',self.initialization))
            return
        payload = {**self.initialization, 'operation_id': operation['id'],
                   'instance_id': operation['plan']['instance_id'], 'release_digest': release.digest}
        self.service.run_management(('initialize_service',), self.migration_environment, input=json.dumps(payload).encode())

    def start(self, operation, release):
        self._resume_started_service=True
        self.service.start(self.runtime_environment)

    def health(self, operation, release):
        expected=self.service.health()
        if self.network_policy is not None:
            class NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self,*args,**kwargs):return None
            opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
            request=urllib.request.Request('http://127.0.0.1:'+str(self.network_policy['port'])+'/health/ready',
                headers={'Authorization':'Bearer '+self.runtime_environment['CONVERSATIONS_HEALTH_TOKEN']})
            try:
                with opener.open(request,timeout=5) as response:
                    body=response.read(4097)
                    if response.status!=200 or len(body)>4096 or json.loads(body)!=expected:
                        raise ValueError('Unmatched service')
            except (OSError,ValueError):
                raise ValueError('独立业务loopback入口未通过实际HTTP身份检查。') from None
        return expected

    def stop(self):
        # Web must release the PG network namespace before the database stops.
        # Never remove data or containers as an installation-failure cleanup.
        if self.service is not None:
            self.service.stop()
        if self.database is not None:
            self.database.stop()
