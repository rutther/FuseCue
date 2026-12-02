"""Persistent owned service container and isolated fixed management commands."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import stat
import time
import uuid
from .docker_control import DockerControl, DockerControlTimeout
from .storage import _checked_directory, _mount_id
from .image_contract import verify_image
from .docker_network import DockerNetwork
from .install_contract import uses_install_fence
from .execution_resources import intent,observed


class DockerServiceError(RuntimeError):
    pass


MANAGEMENT_COMMANDS=(('check','--fail-level','ERROR'),('check_install_target',),
                     ('migrate','--noinput'),('initialize_service',),('provision_database',))


def management_commands(release):
    if uses_install_fence(release):
        return tuple(command for command in MANAGEMENT_COMMANDS if command not in (('migrate','--noinput'),('initialize_service',)))+(('install_step',),)
    return MANAGEMENT_COMMANDS


class DockerServiceTimeout(DockerServiceError, DockerControlTimeout):
    pass


class DockerService(DockerControl):
    error_type = DockerServiceError
    timeout_type = DockerServiceTimeout

    def __init__(self, *, release, instance_id, owner_id, image, control_root, network,
                 python='/usr/local/bin/python', extra_labels=None, register_resource=None, runner=subprocess.run,
                 media_root=None, image_contract=None, network_id=None, loopback_port=None,execution=None,
                 temporary_root=None, deployment_id=None,generation_id=None):
        if generation_id is not None:
            try:
                if not isinstance(generation_id,str) or str(uuid.UUID(generation_id))!=generation_id:
                    raise ValueError()
            except (ValueError,TypeError,AttributeError):
                raise DockerServiceError('应用代次必须绑定明确的版本切换请求。') from None
        if (not isinstance(instance_id, str) or not re.fullmatch('[A-Za-z0-9._-]{1,100}', instance_id)
                or (deployment_id is not None and (not isinstance(deployment_id, str)
                    or not re.fullmatch('[A-Za-z0-9._-]{1,100}', deployment_id) or deployment_id == instance_id))):
            raise DockerServiceError('服务业务或物理部署身份无效。')
        self.deployment_id = instance_id if deployment_id is None else deployment_id
        expected_pg = 'container:siteos-cv-pg-' + hashlib.sha256(self.deployment_id.encode()).hexdigest()[:24]
        if (not isinstance(owner_id, str) or not isinstance(image, str) or not isinstance(network, str)
                or not re.fullmatch('[a-f0-9]{64}', owner_id) or not re.fullmatch('sha256:[a-f0-9]{64}', image)
                or (network != expected_pg and not re.fullmatch('siteos-conversations-[a-z0-9-]{1,64}', network))
                or python not in ('/usr/local/bin/python', '/runtime/venv/bin/python')):
            raise DockerServiceError('服务容器部署配置无效。')
        if deployment_id is not None and network != expected_pg and network_id is None:
            raise DockerServiceError('独立恢复槽位要求固定的专用网络身份。')
        self.release, self.instance_id, self.image, self.network, self.python = release, instance_id, image, network, python
        self.execution=execution
        if (network_id is not None and (not isinstance(network_id,str) or not re.fullmatch('[a-f0-9]{64}',network_id)
                or network!='siteos-conversations-'+hashlib.sha256(self.deployment_id.encode()).hexdigest()[:24])):
            raise DockerServiceError('服务网络固定身份无效。')
        if loopback_port is not None and (type(loopback_port) is not int or not 1024<=loopback_port<=65535 or network_id is None):
            raise DockerServiceError('业务入口要求已核验的独立网络和批准loopback端口。')
        self.network_id, self.loopback_port = network_id, loopback_port
        self.image_contract = dict(image_contract) if isinstance(image_contract, dict) else image_contract
        if self.image_contract is not None and (not isinstance(self.image_contract, dict)
                or set(self.image_contract) != {'bundle_digest', 'recipe_digest'}
                or any(not isinstance(value, str) or not re.fullmatch('[a-f0-9]{64}', value) for value in self.image_contract.values())
                or self.python != '/usr/local/bin/python'):
            raise DockerServiceError('运行镜像发行合同无效。')
        self.root = _checked_directory(Path(control_root))
        if os.name == 'posix' and self.root.stat().st_mode & 0o077:
            raise DockerServiceError('部署控制目录必须仅部署身份可访问。')
        _checked_directory(Path(release.root))
        self.media_root = _checked_directory(Path(media_root)) if media_root is not None else None
        self.media_identity = self._media_identity() if self.media_root else None
        self.temporary_root = _checked_directory(Path(temporary_root)) if temporary_root is not None else None
        self.temporary_identity = self._temporary_identity() if self.temporary_root else None
        self.name = 'siteos-cv-app-' + hashlib.sha256(self.deployment_id.encode()).hexdigest()[:24]
        self.generation_id=generation_id
        if generation_id is not None:
            self.name+='-g'+hashlib.sha256(generation_id.encode()).hexdigest()[:20]
        self.runner, self.register_resource = runner, register_resource or (lambda *_: None)
        self.labels = {'siteos.conversations.instance': self.deployment_id, 'siteos.conversations.owner': owner_id,
                       'siteos.conversations.release': release.digest}
        if generation_id is not None:
            self.labels['siteos.conversations.application_generation']=generation_id
        if deployment_id is not None:
            self.labels['siteos.conversations.business_instance'] = instance_id
        extra_labels = extra_labels or {}
        if set(extra_labels) - {'siteos.plugin.native'} or any(not re.fullmatch('[a-f0-9]{12}', v) for v in extra_labels.values()):
            raise DockerServiceError('额外服务标识无效。')
        self.labels.update(extra_labels)
        if self.image_contract:
            self.labels.update({'siteos.conversations.bundle': self.image_contract['bundle_digest'],
                'siteos.conversations.recipe': self.image_contract['recipe_digest'],
                'siteos.conversations.source': release.digest})

    def _mount_options(self):
        source = str(self.release.root)
        if any(char in source for char in ',\r\n'):
            raise DockerServiceError('程序路径包含不支持的字符。')
        mounts = [] if self.image_contract else ['--mount', 'type=bind,src=' + source + ',dst=/srv/conversations,readonly']
        if self.media_root is not None:
            if self._media_identity() != self.media_identity or any(char in str(self.media_root) for char in ',\r\n'):
                raise DockerServiceError('附件存储已变化或路径无效。')
            mounts.extend(['--mount', 'type=bind,src=' + str(self.media_root) + ',dst=/var/lib/conversations/media'])
        if self.temporary_root is not None:
            if (self._temporary_identity() != self.temporary_identity
                    or any(char in str(self.temporary_root) for char in ',\r\n')):
                raise DockerServiceError('临时文件存储已变化或路径无效。')
            mounts.extend(['--mount', 'type=bind,src=' + str(self.temporary_root) + ',dst=/var/lib/conversations/temporary'])
        return mounts

    def _temporary_identity(self):
        try:
            _checked_directory(self.temporary_root)
            row = self.temporary_root.stat()
            if os.name == 'posix':
                fs = os.statvfs(self.temporary_root)
                if ((row.st_uid, row.st_gid, stat.S_IMODE(row.st_mode)) != (10001, 10001, 0o700)
                        or fs.f_flag & getattr(os, 'ST_RDONLY', 1)):
                    raise DockerServiceError('临时目录不是运行身份的私有可写存储。')
            return row.st_dev, row.st_ino, _mount_id(self.temporary_root)
        except (OSError, ValueError):
            raise DockerServiceError('无法核对原临时文件存储。') from None

    def _media_identity(self):
        _checked_directory(self.media_root)
        stat = self.media_root.stat()
        return stat.st_dev, stat.st_ino, _mount_id(self.media_root)

    def _environment_file(self, values):
        if (not isinstance(values, dict) or any(not re.fullmatch('CONVERSATIONS_[A-Z0-9_]+', key)
                or not isinstance(value, str) or any(char in value for char in '\r\n\0') for key, value in values.items())):
            raise DockerServiceError('服务环境变量无效。')
        body = ''.join(key + '=' + value + '\n' for key, value in sorted(values.items())).encode()
        if len(body) > 32768:
            raise DockerServiceError('服务环境变量过大。')
        _checked_directory(self.root)
        path = self.root / ('service-' + hashlib.sha256(body).hexdigest() + '.env')
        if path.is_symlink():
            raise DockerServiceError('服务配置文件不能是链接。')
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            if not path.is_file() or path.read_bytes() != body or (os.name == 'posix' and path.stat().st_mode & 0o077):
                raise DockerServiceError('服务配置文件不匹配或权限过宽。')
        else:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
        return path

    def _base(self, name, environment, *, include_storage=True):
        if type(include_storage) is not bool or (not include_storage and self.image_contract is None):
            raise DockerServiceError('仅已验证的独立运行镜像可省略业务存储挂载。')
        if self.deployment_id != self.instance_id and (not isinstance(environment, dict)
                or environment.get('CONVERSATIONS_INSTANCE_ID') != self.instance_id
                or environment.get('CONVERSATIONS_RELEASE_DIGEST') != self.release.digest):
            raise DockerServiceError('恢复槽位必须保留已核验的原业务身份与发行版本。')
        self._validate_network()
        self._validate_image()
        args = ['run', '--name', name, '--pull', 'never', '--read-only', '--log-driver', 'none',
                '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges', '--user', '10001:10001',
                '--memory', '384m', '--memory-swap', '384m', '--cpus', '0.75', '--pids-limit', '128',
                '--tmpfs', '/tmp:rw,size=32m,mode=1777', '--network', self.network,
                '--workdir', '/srv/conversations', '--env-file', str(self._environment_file(environment)),
                '-e', 'PYTHONDONTWRITEBYTECODE=1', '-e', 'PYTHONPATH=/srv/conversations',
                '-e', 'DJANGO_SETTINGS_MODULE=service.settings']
        for key, value in sorted(self.labels.items()):
            args.extend(['--label', key + '=' + value])
        if include_storage and self.temporary_root is not None:
            args.extend(['-e', 'TMPDIR=/var/lib/conversations/temporary'])
        return args + (self._mount_options() if include_storage else [])

    def _owned(self, row, name=None, *, allow_created=False):
        expected = ({'8000/tcp':[{'HostIp':'127.0.0.1','HostPort':str(self.loopback_port)}]}
                    if self.loopback_port is not None and (name is None or name==self.name) else {})
        if (row.get('HostConfig',{}).get('PortBindings') or {}) != expected:
            raise DockerServiceError('服务端口绑定不属于批准的loopback入口。')
        if self.network_id is not None:
            networks=row.get('NetworkSettings',{}).get('Networks',{})
            state=row.get('State',{})
            never_started=(allow_created and state.get('Status')=='created'
                and state.get('Running') is False and type(state.get('Pid')) is int and state['Pid']==0
                and state.get('StartedAt')=='0001-01-01T00:00:00Z'
                and type(row.get('RestartCount')) is int and row['RestartCount']==0)
            accepted_ids=('',self.network_id) if never_started else (self.network_id,)
            if (set(networks)!={self.network} or networks[self.network].get('NetworkID') not in accepted_ids):
                raise DockerServiceError('服务实际网络与固定部署身份不匹配。')
            if row.get('State',{}).get('Running'):
                actual={key:value for key,value in (row.get('NetworkSettings',{}).get('Ports') or {}).items() if value}
                if actual!=expected:
                    raise DockerServiceError('服务实际监听端口与批准入口不匹配。')
        if self.image_contract is not None:
            for mount in row.get('Mounts', []):
                permitted_tmp = mount.get('Type') == 'tmpfs' and mount.get('Destination') == '/tmp'
                permitted_media = (self.media_root is not None and mount.get('Type') == 'bind'
                    and mount.get('Source') == str(self.media_root)
                    and mount.get('Destination') == '/var/lib/conversations/media' and mount.get('RW') is True)
                permitted_temporary = (self.temporary_root is not None and mount.get('Type') == 'bind'
                    and mount.get('Source') == str(self.temporary_root)
                    and mount.get('Destination') == '/var/lib/conversations/temporary' and mount.get('RW') is True)
                if not (permitted_tmp or permitted_media or permitted_temporary):
                    raise DockerServiceError('运行镜像容器包含未批准的代码、依赖或控制挂载。')
        if self.media_root is not None:
            self._mount_options()
            if not any(mount.get('Type') == 'bind' and mount.get('Source') == str(self.media_root)
                       and mount.get('Destination') == '/var/lib/conversations/media' and mount.get('RW') is True
                       for mount in row.get('Mounts', [])):
                raise DockerServiceError('服务附件挂载与当前部署不匹配。')
        if self.temporary_root is not None:
            self._mount_options()
            if not any(mount.get('Type') == 'bind' and mount.get('Source') == str(self.temporary_root)
                    and mount.get('Destination') == '/var/lib/conversations/temporary' and mount.get('RW') is True
                    for mount in row.get('Mounts', [])):
                raise DockerServiceError('服务临时文件挂载与当前部署不匹配。')
        if (row.get('Name') != '/' + (name or self.name) or row.get('Image') != self.image
                or any(row.get('Config', {}).get('Labels', {}).get(key) != value for key, value in self.labels.items())
                or row.get('Config', {}).get('Labels', {}).get('siteos.conversations.business_instance')
                    != self.labels.get('siteos.conversations.business_instance')
                or not self._network_matches(row.get('HostConfig', {}).get('NetworkMode'))
                or (self.image_contract is None and not any(mount.get('Type') == 'bind' and mount.get('Source') == str(self.release.root)
                           and mount.get('Destination') == '/srv/conversations' and mount.get('RW') is False
                           for mount in row.get('Mounts', [])))
                or (self.image_contract is not None and any(mount.get('Destination') == '/srv/conversations' for mount in row.get('Mounts', [])))):
            raise DockerServiceError('服务容器不属于当前部署，拒绝操作。')
        return row

    def _validate_image(self):
        if self.image_contract is None:
            return
        row = self._inspect(self.image)
        try:
            verify_image(row, self.image, {key: value for key, value in self.labels.items()
                if key in {'siteos.conversations.bundle', 'siteos.conversations.recipe', 'siteos.conversations.source'}})
        except ValueError:
            raise DockerServiceError('运行镜像与已批准发行合同不匹配。') from None

    def _validate_network(self):
        if self.network_id is not None:
            DockerNetwork(instance_id=self.deployment_id,owner_id=self.labels['siteos.conversations.owner'],
                          runner=self.runner).validate(self.network_id)

    def _network_matches(self, actual):
        if not self.network.startswith('container:'):
            return actual == self.network
        target = self.network.removeprefix('container:')
        row = self._inspect(target)
        if (not row or row.get('Name') != '/' + target
                or any(row.get('Config', {}).get('Labels', {}).get(key) != self.labels[key]
                       for key in ('siteos.conversations.instance', 'siteos.conversations.owner'))):
            return False
        # Docker stores the resolved container ID rather than the input name.
        return actual == 'container:' + row.get('Id', '')

    def run_management(self, arguments, environment, *, input=None):
        if tuple(arguments) not in management_commands(self.release):
            raise DockerServiceError('未允许的服务管理命令。')
        self.release.revalidate()
        name = 'siteos-cv-job-' + uuid.uuid4().hex[:24]
        args = self._base(name, environment)
        action=None
        if self.execution is not None and tuple(arguments)==('install_step',):
            payload=json.loads(input)
            validator=getattr(type(self.execution),'validate_step',None)
            if callable(validator):self.execution.validate_step(payload)
            elif payload.get('operation_id')!=self.execution.operation_id or payload.get('epoch')!=self.execution.epoch:
                raise DockerServiceError('管理步骤与资源记录代次不一致。')
            action=payload.get('action')
        elif self.execution is not None and tuple(arguments)==('provision_database',):
            payload=json.loads(input)
            if payload.get('operation_id')!=self.execution.operation_id or payload.get('instance_id')!=self.instance_id:
                raise DockerServiceError('数据库核对与原操作身份不匹配。')
            if payload.get('mode')=='inspect':action='inspect'
        record=intent(self.execution,'container',name,{'role':'management','name':name,'image':self.image,
            'owner_id':self.labels['siteos.conversations.owner'],'command':list(arguments),'action':action})
        self.register_resource(name, self.image)
        try:
            # A schema migration can legitimately exceed short control calls,
            # especially on an independent low-capacity host. Keep a fixed
            # bounded budget; only the validated migration step receives it.
            timeout=600 if action=='migrate' or tuple(arguments)==('migrate','--noinput') else 120
            result = self._run(args + ['--interactive', '--entrypoint', self.python, self.image, '-B',
                    '/srv/conversations/manage.py', *arguments], input=input, check=False, timeout=timeout)
            if result.returncode:
                raise DockerServiceError('候选管理步骤失败，未输出可能含秘密的详细日志。')
        finally:
            row = self._inspect(name)
            if row:
                self._owned(row, name)
                observed(record,{'id':row['Id']})
                self._run(['rm', '--force', name])
        return result

    def start(self, environment):
        self.release.revalidate()
        # Validate configuration even if the container already exists.
        args = self._base(self.name, environment)
        record=intent(self.execution,'container',self.name,{'role':'service','name':self.name,'image':self.image,
            'owner_id':self.labels['siteos.conversations.owner'],'command':[],'action':None})
        row = self._inspect()
        if row:
            self._owned(row)
            current = dict(item.split('=', 1) for item in row.get('Config', {}).get('Env', []) if item.startswith('CONVERSATIONS_') and '=' in item)
            if current != environment:
                raise DockerServiceError('现有服务配置与请求不同，必须通过明确的升级或轮换流程。')
            if not row.get('State', {}).get('Running'):
                self._run(['start', self.name])
        else:
            self.register_resource(self.name, self.image)
            if self.loopback_port is not None:
                args += ['--publish','127.0.0.1:'+str(self.loopback_port)+':8000/tcp']
            self._run(args + ['--detach', '--restart', 'unless-stopped', '--entrypoint', self.python, self.image,
                 '-B', '-m', 'gunicorn', 'service.wsgi:application', '--bind', '0.0.0.0:8000',
                 '--workers', '1', '--timeout', '30', '--access-logfile', '/dev/null', '--error-logfile', '/dev/null'])
        if self.execution is not None:observed(record,{'id':self._owned(self._inspect() or {})['Id']})
        return self.health()

    def health(self, *, container_id=None):
        if container_id is not None and (not isinstance(container_id,str) or not re.fullmatch('[a-f0-9]{64}',container_id)):
            raise DockerServiceError('健康检查容器身份无效。')
        deadline = time.monotonic() + 90
        for _ in range(60):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            row = self._owned(self._inspect(container_id) or {}) if container_id is not None else self._owned(self._inspect() or {})
            if container_id is not None and row.get('Id')!=container_id:
                raise DockerServiceError('健康检查中的原容器身份已变化。')
            if not row.get('State', {}).get('Running'):
                raise DockerServiceError('服务容器未能保持运行。')
            try:
                response = self._run(['exec', container_id or self.name, self.python, '-B', '-m', 'service.health_probe'],
                                     check=False, timeout=min(10, remaining))
            except DockerControlTimeout:
                time.sleep(0.5)
                continue
            if response.returncode == 0:
                try:
                    health = json.loads(response.stdout)
                except ValueError:
                    raise DockerServiceError('服务就绪响应无效。') from None
                if health == {'status': 'ready', 'instance_id': self.instance_id, 'release_digest': self.release.digest}:
                    return health
                raise DockerServiceError('服务身份与候选不匹配。')
            if response.stderr.strip() != b'Service is not ready.':
                raise DockerServiceError('服务健康探针无法正常执行。')
            time.sleep(0.5)
        raise DockerServiceError('服务就绪检查超时。')

    def stop(self):
        row = self._inspect()
        if row:
            self._owned(row)
            self._run(['stop', '--time', '15', self.name], timeout=25)

    def status(self):
        row = self._inspect()
        if row is None:
            return {'state': 'absent'}
        self._owned(row)
        return {'state': 'running' if row.get('State', {}).get('Running') else 'stopped', 'container_id': row['Id']}

    def remove_container(self):
        row = self._inspect()
        if row:
            self._owned(row)
            self._run(['rm', '--force', self.name])
