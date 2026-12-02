"""One fixed packaged backup CLI, with durable create-before-start identity.

No arbitrary argv, code bind, Docker socket, recovery key value or database
password is accepted through the public control protocol. Unknown outcomes
retain the exact job for explicit reconciliation, never forced deletion.
"""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import uuid

from .docker_control import DockerControl
from .docker_service import DockerService
from .release import PG_BACKUP_CLIENT_CAPABILITY
from .storage import _checked_directory


class BackupJob(DockerControl):
    error_type = ValueError

    def __init__(self, service, data, key_file, request_id, contract_hash, max_bytes):
        if (not isinstance(service, DockerService) or service.image_contract is None
                or PG_BACKUP_CLIENT_CAPABILITY not in service.release.capabilities
                or not isinstance(request_id, str) or str(uuid.UUID(request_id)) != request_id
                or not isinstance(contract_hash, str) or not re.fullmatch('[a-f0-9]{64}', contract_hash)
                or type(max_bytes) is not int or not 1024**2 <= max_bytes <= 1024**4):
            raise ValueError('包内备份任务身份、能力或容量无效。')
        self.service, self.runner = service, service.runner
        self.data, self.key_file = Path(data), Path(key_file)
        if any(not path.is_absolute() or any(c in str(path) for c in '\x00\r\n,') for path in (self.data, self.key_file)):
            raise ValueError('备份任务要求明确私有路径。')
        self.data_identity = self._data_identity()
        self.key_identity = self._key_identity()
        self.name = 'siteos-cv-backup-' + uuid.UUID(request_id).hex[:24]
        self.labels = {**service.labels, 'siteos.conversations.backup-request': request_id,
                       'siteos.conversations.backup-contract': contract_hash}
        self.command = ['service_backup', 'create', '--root', '/var/lib/conversations/backup',
            '--key-file', '/run/secrets/backup-key', '--request-key', request_id, '--max-bytes', str(max_bytes)]
        self.environment = None

    def _data_identity(self):
        _checked_directory(self.data)
        row = self.data.stat()
        return row.st_dev, row.st_ino

    def _key_identity(self):
        _checked_directory(self.key_file.parent)
        row = self.key_file.lstat()
        if (not stat.S_ISREG(row.st_mode) or row.st_nlink != 1 or row.st_size != 32
                or (os.name == 'posix' and (row.st_uid != 10001 or stat.S_IMODE(row.st_mode) != 0o400))):
            raise ValueError('备份任务密钥副本不符合私有只读契约。')
        return row.st_dev, row.st_ino, hashlib.sha256(self.key_file.read_bytes()).hexdigest()

    def _storage_check(self):
        if self._data_identity() != self.data_identity or self._key_identity() != self.key_identity:
            raise ValueError('备份任务的存储或私有密钥副本已变化。')

    def inspected(self, *, allow_created=False):
        from .recovery_resources import _container_state, _isolated, _environment
        row = self._inspect(self.name)
        if row is None:
            raise ValueError('原备份容器不存在，不能假定已经执行成功。')
        service = self.service
        state = _container_state(row)
        config, host = row.get('Config', {}), row.get('HostConfig', {})
        if (row.get('Name') != '/' + self.name or row.get('Image') != service.image
                or any(config.get('Labels', {}).get(key) != value for key, value in self.labels.items())
                or config.get('Entrypoint') != [service.python]
                or config.get('Cmd') != ['-B', '/srv/conversations/manage.py', *self.command]
                or not service._network_matches(host.get('NetworkMode')) or host.get('PortBindings') not in (None, {})):
            raise ValueError('备份容器的命令、发行或归属已变化。')
        if service.network_id is not None:
            networks = row.get('NetworkSettings', {}).get('Networks', {})
            # Docker resolves a planned endpoint only at start. The approved
            # host network itself is still verified immediately before start.
            expected = {'', service.network_id} if allow_created and state['status'] == 'created' else {service.network_id}
            if set(networks) != {service.network} or networks[service.network].get('NetworkID') not in expected:
                raise ValueError('备份容器实际网络身份不匹配。')
        _isolated(row, '10001:10001')
        _environment(row, self.environment)
        allowed = {('bind', str(self.data), '/var/lib/conversations/backup', True),
                   ('bind', str(self.key_file), '/run/secrets/backup-key', False)}
        if service.media_root is not None:
            allowed.add(('bind', str(service.media_root), '/var/lib/conversations/media', True))
        if service.temporary_root is not None:
            allowed.add(('bind', str(service.temporary_root), '/var/lib/conversations/temporary', True))
        seen = []
        for mount in row.get('Mounts', []):
            if mount.get('Type') == 'tmpfs' and mount.get('Destination') == '/tmp':
                continue
            seen.append((mount.get('Type'), mount.get('Source'), mount.get('Destination'), mount.get('RW')))
        if len(seen) != len(allowed) or set(seen) != allowed:
            raise ValueError('备份容器存在额外挂载或缺少批准存储。')
        allowed_states = {'created', 'exited'} if allow_created else {'exited'}
        if (state['status'] not in allowed_states or state['running'] or state['exit_code'] != 0
                or row['State'].get('OOMKilled', False)):
            raise ValueError('备份容器仍在执行、结果未知或没有正常结束。')
        self._storage_check()
        return row

    def run(self, environment, *, on_created=None):
        self._storage_check()
        self.service.release.revalidate()
        self.environment = dict(environment)
        if self._inspect(self.name) is not None:
            raise ValueError('已有同一备份容器，必须核对原任务，不能重新启动。')
        args = self.service._base(self.name, self.environment)
        if not args or args[0] != 'run':
            raise ValueError('固定任务运行合同无效。')
        args = ['create', *args[1:]]
        for key, value in self.labels.items():
            if key not in self.service.labels:
                args.extend(['--label', key + '=' + value])
        args += ['--mount', 'type=bind,src=' + str(self.data) + ',dst=/var/lib/conversations/backup',
                 '--mount', 'type=bind,src=' + str(self.key_file) + ',dst=/run/secrets/backup-key,readonly',
                 '--entrypoint', self.service.python, self.service.image, '-B', '/srv/conversations/manage.py', *self.command]
        created = self._run(args)
        identity = created.stdout.decode('ascii').strip()
        if not re.fullmatch('[a-f0-9]{64}', identity):
            raise ValueError('备份容器创建结果未确认。')
        return self.start_created(self.environment, identity, on_created=on_created)

    def start_created(self, environment, identity, *, on_created=None):
        self.environment = dict(environment)
        self.service.release.revalidate()
        self.service._validate_network()
        row = self.inspected(allow_created=True)
        if (row['Id'] != identity or row['State']['Status'] != 'created'
                or row['State'].get('StartedAt') != '0001-01-01T00:00:00Z'):
            raise ValueError('原备份容器不能证明从未启动，未继续或重新创建。')
        if on_created is not None:
            on_created(identity)
        result = self._run(['start', '--attach', identity], timeout=600)
        self.inspected()
        if not isinstance(result.stdout, bytes) or len(result.stdout) > 4096:
            raise ValueError('包内备份结果超出约定范围。')
        try:
            value = json.loads(result.stdout)
            if (not isinstance(value, dict) or set(value) != {'id', 'kind', 'state', 'phase', 'epoch', 'updated_at'}
                    or str(uuid.UUID(value['id'])) != value['id'] or value['kind'] != 'backup'
                    or value['state'] != 'succeeded' or value['phase'] != 'complete'
                    or type(value['epoch']) is not int or value['epoch'] < 1
                    or type(value['updated_at']) not in (int, float) or not math.isfinite(value['updated_at'])):
                raise ValueError()
        except (ValueError, TypeError, KeyError, AttributeError):
            raise ValueError('包内备份没有返回有效的完成凭据。') from None
        return value

    def remove_finished(self, identity):
        row = self.inspected()
        if row['Id'] != identity:
            raise ValueError('原备份容器身份已变化，未删除。')
        self._run(['rm', identity])
