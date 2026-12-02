"""Fixed signed provision/restore CLI, create-ID persistence before execution.

No arbitrary management argv, shell, host code or Docker socket is accepted.
Only private worker stdin may carry database provisioning material. Unknown
outcomes preserve their exact child instead of deleting or repeating it.
"""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat

from .backup_archive import _digest, HEADER_LIMIT
from .backup_requests import _identity
from .docker_control import DockerControl
from .docker_service import DockerService
from .release import PG_BACKUP_CLIENT_CAPABILITY
from .storage import _checked_directory, _mount_id


class RestoreJob(DockerControl):
    error_type = ValueError

    def __init__(self, service, request_id, contract_hash, *, action, data=None, key_file=None,
                 source=None, source_sha256=None, max_bytes=None, expected_database=None):
        if (not isinstance(service, DockerService) or service.image_contract is None
                or PG_BACKUP_CLIENT_CAPABILITY not in service.release.capabilities
                or action not in ('provision', 'restore') or not isinstance(contract_hash, str)
                or not re.fullmatch('[a-f0-9]{64}', contract_hash)):
            raise ValueError('恢复固定子任务的发行能力或身份无效。')
        self.service, self.runner, self.action = service, service.runner, action
        self.request_id = _identity(request_id)
        self.name = 'siteos-cv-job-' + hashlib.sha256((request_id + ':' + action).encode()).hexdigest()[:24]
        self.labels = {**service.labels, 'siteos.conversations.restore-request': request_id,
                       'siteos.conversations.restore-contract': contract_hash, 'siteos.conversations.restore-stage': action}
        self.environment = None
        self.expected_database = expected_database
        self.data = self.key_file = self.source = None
        if action == 'provision':
            if (not isinstance(expected_database, str) or not re.fullmatch('conv_[a-f0-9]{24}', expected_database)
                    or any(value is not None for value in (data, key_file, source, source_sha256, max_bytes))):
                raise ValueError('数据库准备子任务不接受归档挂载或任意数据库名称。')
            self.command = ['provision_database']
        else:
            if (type(max_bytes) is not int or not 1024**2 <= max_bytes <= 1024**4
                    or not isinstance(source_sha256, str) or not re.fullmatch('[a-f0-9]{64}', source_sha256)
                    or any(value is None for value in (data, key_file, source))):
                raise ValueError('恢复任务要求已认证的明确密文、恢复key和限额。')
            self.max_bytes, self.source_sha256 = max_bytes, source_sha256
            self.data, self.key_file, self.source = map(Path, (data, key_file, source))
            for path in (self.data, self.key_file, self.source):
                if not path.is_absolute() or any(char in str(path) for char in ',\0\r\n'):
                    raise ValueError('恢复子任务路径无效。')
            self.data_identity = self._data_identity()
            self.key_identity = self._file_identity(self.key_file, 32, exact_size=32)
            self.source_identity = self._file_identity(self.source, max_bytes + HEADER_LIMIT + 64, digest=source_sha256)
            self.command = ['service_backup', 'restore', '--root', '/var/lib/conversations/recovery',
                '--key-file', '/run/secrets/recovery-key', '--source', '/run/recovery/source.scb',
                '--request-key', request_id, '--max-bytes', str(max_bytes)]

    def _data_identity(self):
        _checked_directory(self.data); row = self.data.stat()
        return row.st_dev, row.st_ino, _mount_id(self.data)

    @staticmethod
    def _file_identity(path, limit, *, exact_size=None, digest=None):
        _checked_directory(path.parent)
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
        with os.fdopen(fd, 'rb') as stream:
            row = os.fstat(stream.fileno())
            if (not stat.S_ISREG(row.st_mode) or row.st_nlink != 1 or row.st_size > limit
                    or (exact_size is not None and row.st_size != exact_size)
                    or (os.name == 'posix' and (row.st_uid != 10001 or row.st_gid != 10001
                                              or stat.S_IMODE(row.st_mode) != 0o400))):
                raise ValueError('恢复子任务只接受私有只读普通文件。')
            _, actual = _digest(stream, limit)
            after = os.fstat(stream.fileno())
            fields = ('st_dev','st_ino','st_size','st_mode','st_uid','st_gid','st_mtime_ns','st_ctime_ns')
            identity = tuple(getattr(row, key) for key in fields)
            if identity != tuple(getattr(after, key) for key in fields) or (digest is not None and actual != digest):
                raise ValueError('恢复子任务密文或私有材料已变化。')
            return (*identity, actual)

    def _storage_check(self):
        if self.action == 'restore' and (self._data_identity() != self.data_identity
                or self._file_identity(self.key_file, 32, exact_size=32) != self.key_identity
                or self._file_identity(self.source, self.max_bytes + HEADER_LIMIT + 64,
                                       digest=self.source_sha256) != self.source_identity):
            raise ValueError('恢复子任务的批准存储或密钥已变化。')

    def extra_mounts(self):
        return [] if self.action == 'provision' else [
            (self.data, '/var/lib/conversations/recovery', True),
            (self.key_file, '/run/secrets/recovery-key', False), (self.source, '/run/recovery/source.scb', False)]

    def mounts(self):
        return self.extra_mounts() + ([(self.service.media_root, '/var/lib/conversations/media', True)]
            if self.service.media_root is not None else []) + ([(self.service.temporary_root, '/var/lib/conversations/temporary', True)]
            if self.service.temporary_root is not None else [])

    def inspected(self, *, allow_created=False):
        return self._inspected(allow_created=allow_created,require_success=True)

    def _inspected(self, *, allow_created, require_success):
        """Shared contract reader; writers always use success-only inspected()."""
        if type(allow_created) is not bool or type(require_success) is not bool:
            raise ValueError('固定任务观察方式必须明确。')
        from .recovery_resources import _container_state, _isolated, _environment
        row = self._inspect(self.name)
        if row is None:
            raise ValueError('原恢复子任务不存在，不假定成功。')
        state = _container_state(row); config, host = row.get('Config', {}), row.get('HostConfig', {})
        if (row.get('Name') != '/' + self.name or row.get('Image') != self.service.image
                or any(config.get('Labels', {}).get(key) != value for key, value in self.labels.items())
                or config.get('Entrypoint') != [self.service.python]
                or config.get('Cmd') != ['-B','/srv/conversations/manage.py',*self.command]
                or not self.service._network_matches(host.get('NetworkMode')) or host.get('PortBindings') not in (None, {})):
            raise ValueError('恢复子任务命令、发行或归属不匹配。')
        if self.service.network_id is not None:
            networks = row.get('NetworkSettings', {}).get('Networks', {})
            expected = {'', self.service.network_id} if allow_created and state['status'] == 'created' else {self.service.network_id}
            if set(networks) != {self.service.network} or networks[self.service.network].get('NetworkID') not in expected:
                raise ValueError('恢复子任务网络身份不匹配。')
        _isolated(row, '10001:10001'); _environment(row, self.environment)
        seen = []
        for mount in row.get('Mounts', []):
            if mount.get('Type') == 'tmpfs' and mount.get('Destination') == '/tmp': continue
            seen.append((mount.get('Type'),mount.get('Source'),mount.get('Destination'),mount.get('RW')))
        expected = {('bind',str(path),target,rw) for path,target,rw in self.mounts()}
        if len(seen) != len(expected) or set(seen) != expected:
            raise ValueError('恢复子任务包含未批准挂载。')
        if (state['status'] not in ({'created','exited'} if allow_created else {'exited'})
                or state['running'] or (require_success and (state['exit_code'] != 0 or row['State'].get('OOMKilled', False)))):
            raise ValueError('恢复子任务仍在运行、失败或结果未知。')
        self._storage_check()
        return row

    def receipt(self, value):
        try:
            if self.action == 'provision':
                if value != {'status':'prepared','database':self.expected_database}: raise ValueError()
            elif (not isinstance(value, dict) or set(value) != {'id','kind','state','phase','epoch','updated_at'}
                    or _identity(value['id']) != value['id'] or value['kind'] != 'restore'
                    or value['state'] != 'awaiting_activation' or value['phase'] != 'verified'
                    or type(value['epoch']) is not int or value['epoch'] < 1
                    or type(value['updated_at']) not in (int,float) or not math.isfinite(value['updated_at'])):
                raise ValueError()
        except (ValueError, TypeError, KeyError):
            raise ValueError('固定子任务未返回批准的已验证结果。') from None
        return value

    def _validate_input(self,input):
        if self.action == 'provision':
            try:
                if not isinstance(input, bytes) or len(input) > 16384: raise ValueError()
                payload = json.loads(input)
                if (not isinstance(payload, dict) or set(payload) != {'operation_id','instance_id','admin_password','marker_key','values'}
                        or payload['operation_id'] != self.request_id or payload['instance_id'] != self.service.deployment_id
                        or not isinstance(payload['values'], dict) or payload['values'].get('database') != self.expected_database):
                    raise ValueError()
            except (ValueError, TypeError):
                raise ValueError('数据库准备stdin必须绑定原恢复请求和物理槽位。') from None
        elif input is not None:
            raise ValueError('恢复子任务不接受任意stdin。')
        return self.action == 'provision'

    def _base_args(self,environment):
        return self.service._base(self.name,environment)

    def run(self, environment, *, on_created, input=None, before_mutation=None):
        if not callable(on_created): raise ValueError('必须持久记录实际子任务ID。')
        if before_mutation is not None and not callable(before_mutation):
            raise ValueError('子任务变更前检查必须是当前执行者的明确授权核对。')
        interactive=self._validate_input(input)
        self._storage_check(); self.service.release.revalidate(); self.environment = dict(environment)
        if self._inspect(self.name) is not None:
            raise ValueError('已有原恢复子任务，须核对原ID，不会重复创建。')
        args = self._base_args(self.environment)
        if not args or args[0] != 'run': raise ValueError('固定恢复运行合同无效。')
        args = ['create', *args[1:]]
        if interactive: args += ['--interactive']
        for key,value in self.labels.items():
            if key not in self.service.labels: args += ['--label',key+'='+value]
        for path,target,rw in self.extra_mounts():
            args += ['--mount','type=bind,src='+str(path)+',dst='+target+('' if rw else ',readonly')]
        args += ['--entrypoint',self.service.python,self.service.image,'-B','/srv/conversations/manage.py',*self.command]
        if before_mutation is not None:before_mutation()
        identifier = self._run(args).stdout.decode('ascii').strip()
        if not re.fullmatch('[a-f0-9]{64}',identifier): raise ValueError('恢复子任务创建ID未确认。')
        row = self.inspected(allow_created=True)
        if (row['Id'] != identifier or row['State']['Status'] != 'created'
                or row['State'].get('StartedAt') != '0001-01-01T00:00:00Z'):
            raise ValueError('原恢复子任务不能证明从未启动。')
        on_created(identifier)
        self.service._validate_network(); self._storage_check()
        if before_mutation is not None:before_mutation()
        result = self._run(['start','--attach',*(['--interactive'] if interactive else []),identifier],
                           input=input, timeout=600)
        self.inspected()
        if not isinstance(result.stdout,bytes) or len(result.stdout) > 4096: raise ValueError('固定子任务结果超限。')
        try: value = json.loads(result.stdout)
        except ValueError: raise ValueError('固定子任务结果无效。') from None
        return self.receipt(value)

    def remove_finished(self, identity):
        row = self.inspected()
        if row['Id'] != identity: raise ValueError('恢复子任务实际ID已变化。')
        self._run(['rm',identity])

    def start_existing(self,identity,environment,*,before_start):
        """Continue the exact observed restore child, only if never started."""
        if (self.action!='restore' or not isinstance(identity,str) or not re.fullmatch('[a-f0-9]{64}',identity)
                or not callable(before_start)):
            raise ValueError('只允许继续已登记的原未启动还原子任务。')
        self.environment=dict(environment);self.service.release.revalidate()
        row=self.inspected(allow_created=True);state=row['State']
        if (row['Id']!=identity or state['Status']!='created' or state.get('Running') or state.get('Pid')!=0
                or state.get('StartedAt')!='0001-01-01T00:00:00Z'):
            raise ValueError('原还原子任务已启动或身份已变化，未重新执行。')
        self.service._validate_network();self._storage_check();before_start()
        result=self._run(['start','--attach',identity],timeout=600)
        row=self.inspected()
        if row['Id']!=identity or not isinstance(result.stdout,bytes) or len(result.stdout)>4096:
            raise ValueError('原还原子任务完成结果无法核对。')
        try:value=json.loads(result.stdout)
        except ValueError:raise ValueError('原还原子任务未返回有效完成凭据。') from None
        return self.receipt(value)
