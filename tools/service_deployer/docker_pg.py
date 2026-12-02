"""Owned PostgreSQL container with a selected host data directory.

Runs only on the privileged deployment side. The web process never receives a
Docker socket. Images are pinned local IDs; this module never pulls images,
formats disks, deletes database files, or adopts foreign resources.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import time
from .storage import _checked_directory, _mount_id
from .docker_control import DockerControl, DockerControlTimeout
from .docker_network import DockerNetwork


class DockerPostgresError(RuntimeError):
    pass


class DockerPostgresTimeout(DockerPostgresError, DockerControlTimeout):
    pass


class DockerPostgres(DockerControl):
    error_type = DockerPostgresError
    timeout_type = DockerPostgresTimeout
    def __init__(self, *, root, instance_id, owner_id, image, uid, gid, password,
                 network='none', extra_labels=None, expected_root_identity=None, runner=subprocess.run, network_id=None):
        if (not re.fullmatch(r'[A-Za-z0-9._-]{1,100}', instance_id)
                or not re.fullmatch('[a-f0-9]{64}', owner_id)
                or not re.fullmatch('sha256:[a-f0-9]{64}', image)
                or type(uid) is not int or type(gid) is not int or uid <= 0 or gid <= 0
                or not isinstance(password, str) or not 32 <= len(password) <= 512
                or (network != 'none' and not re.fullmatch('siteos-conversations-[a-z0-9-]{1,64}', network))):
            raise DockerPostgresError('数据库容器配置无效。')
        self.root = _checked_directory(Path(root))
        if any(char in str(self.root) for char in ',\r\n'):
            raise DockerPostgresError('数据库存储路径包含不支持的字符。')
        self.instance_id, self.owner_id, self.image = instance_id, owner_id, image
        self.uid, self.gid, self.password, self.network, self.runner = uid, gid, password, network, runner
        if network_id is not None and (not isinstance(network_id,str) or not re.fullmatch('[a-f0-9]{64}',network_id)
                or network!='siteos-conversations-'+hashlib.sha256(instance_id.encode()).hexdigest()[:24]):
            raise DockerPostgresError('数据库网络固定身份无效。')
        self.network_id=network_id
        self.name = 'siteos-cv-pg-' + hashlib.sha256(instance_id.encode()).hexdigest()[:24]
        self.directory = self.root / self.name
        self.data = self.directory / 'postgres'
        self.password_file = self.directory / 'postgres-password'
        self.labels = {'siteos.conversations.instance': instance_id, 'siteos.conversations.owner': owner_id}
        extra_labels = extra_labels or {}
        if set(extra_labels) - {'siteos.plugin.native'} or any(not re.fullmatch('[a-f0-9]{12}', v) for v in extra_labels.values()):
            raise DockerPostgresError('额外容器标识无效。')
        self.labels.update(extra_labels)
        stat = self.root.stat()
        self.root_identity = (stat.st_dev, stat.st_ino, _mount_id(self.root))
        if expected_root_identity != {'device': stat.st_dev, 'inode': stat.st_ino, 'mount_id': self.root_identity[2]}:
            raise DockerPostgresError('数据库磁盘与安装计划固定的目标不一致。')

    def _owned(self, row, *, allow_created=False):
        if (row.get('HostConfig',{}).get('NetworkMode')!=self.network
                or (row.get('HostConfig',{}).get('PortBindings') or {})):
            raise DockerPostgresError('数据库网络或端口已变化，不允许公开数据库。')
        if self.network_id is not None:
            networks=row.get('NetworkSettings',{}).get('Networks',{})
            expected = {'', self.network_id} if allow_created and row.get('State',{}).get('Status') == 'created' else {self.network_id}
            if set(networks)!={self.network} or networks[self.network].get('NetworkID') not in expected:
                raise DockerPostgresError('数据库实际网络与固定身份不匹配。')
        if (row.get('Name') != '/' + self.name or row.get('Image') != self.image
                or any(row.get('Config', {}).get('Labels', {}).get(key) != value for key, value in self.labels.items())
                or not any(mount.get('Type') == 'bind' and mount.get('Source') == str(self.data)
                           and mount.get('Destination') == '/var/lib/postgresql' and mount.get('RW') is True
                           for mount in row.get('Mounts', []))):
            raise DockerPostgresError('数据库容器不属于当前部署，拒绝操作。')
        return row

    def _prepare_directory(self):
        _checked_directory(self.root)
        stat = self.root.stat()
        if (stat.st_dev, stat.st_ino, _mount_id(self.root)) != self.root_identity:
            raise DockerPostgresError('数据库存储根或挂载已变化。')
        marker = {'instance_id': self.instance_id, 'owner_id': self.owner_id, 'image': self.image}
        marker_file = self.directory / 'owner.json'
        if self.directory.exists():
            _checked_directory(self.directory)
            if marker_file.is_symlink() or not marker_file.is_file() or json.loads(marker_file.read_text()) != marker:
                raise DockerPostgresError('数据库目录归属不匹配，拒绝覆盖。')
            _checked_directory(self.data)
            if self.password_file.is_symlink() or not self.password_file.is_file() or not secrets.compare_digest(self.password_file.read_text(), self.password):
                raise DockerPostgresError('数据库凭据与已保存目录不一致。')
            return
        if os.name != 'posix':
            raise DockerPostgresError('受管数据库部署当前要求Linux主机。')
        self.directory.mkdir(mode=0o755)
        with marker_file.open('x') as stream:
            json.dump(marker, stream)
        marker_file.chmod(0o600)
        self.data.mkdir(mode=0o700)
        os.chown(self.data, self.uid, self.gid)
        fd = os.open(self.password_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as stream:
            stream.write(self.password)
            stream.flush()
            os.fsync(stream.fileno())
        os.chown(self.password_file, self.uid, self.gid)

    def ensure(self, *, on_created=None):
        if on_created is not None and not callable(on_created):
            raise DockerPostgresError('数据库创建回执处理器无效。')
        if self.network_id is not None:
            DockerNetwork(instance_id=self.instance_id,owner_id=self.owner_id,runner=self.runner).validate(self.network_id)
        row = self._inspect()
        if row:
            if on_created is not None:
                raise DockerPostgresError('恢复槽位已有数据库容器，必须核对原任务，不会重新创建或启动。')
            self._owned(row)
        self._prepare_directory()
        if row is None:
            args = ['run', '--detach', '--name', self.name, '--pull', 'never', '--restart', 'unless-stopped',
                    '--read-only', '--log-driver', 'none', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
                    '--cpus', '0.75', '--memory', '384m', '--memory-swap', '384m', '--pids-limit', '128',
                    '--shm-size', '32m', '--user', f'{self.uid}:{self.gid}', '--network', self.network,
                    '--tmpfs', '/tmp:rw,size=16m,mode=1777', '--tmpfs', '/var/run/postgresql:rw,size=16m,mode=1777',
                    '--mount', 'type=bind,src=' + str(self.data) + ',dst=/var/lib/postgresql',
                    '--mount', 'type=bind,src=' + str(self.password_file) + ',dst=/run/secrets/postgres-password,readonly',
                    '-e', 'PGDATA=/var/lib/postgresql/data', '-e', 'POSTGRES_PASSWORD_FILE=/run/secrets/postgres-password']
            for key, value in sorted(self.labels.items()):
                args.extend(['--label', key + '=' + value])
            args.extend([self.image, 'postgres', '-c', 'shared_buffers=32MB', '-c', 'max_wal_size=128MB', '-c', 'min_wal_size=80MB'])
            if on_created is None:
                self._run(args)
            else:
                result = self._run(['create', *args[2:]])
                identity = result.stdout.decode('ascii').strip()
                if not re.fullmatch('[a-f0-9]{64}', identity):
                    raise DockerPostgresError('数据库创建结果未确认。')
                created = self._owned(self._inspect(identity) or {}, allow_created=True)
                state = created.get('State', {})
                if (created.get('Id') != identity or state.get('Status') != 'created' or state.get('Running')
                        or state.get('Pid') != 0 or state.get('StartedAt') != '0001-01-01T00:00:00Z'):
                    raise DockerPostgresError('数据库不能证明尚未启动。')
                on_created(identity)
                self._run(['start', identity])
        elif not row.get('State', {}).get('Running'):
            self._run(['start', self.name])
        for _ in range(60):
            row = self._owned(self._inspect() or {})
            if not row.get('State', {}).get('Running'):
                raise DockerPostgresError('数据库容器未能保持运行。')
            if self._run(['exec', self.name, 'pg_isready', '-h', '127.0.0.1', '-U', 'postgres'], check=False).returncode == 0:
                return self.status()
            time.sleep(0.5)
        raise DockerPostgresError('数据库就绪检查超时。')

    def status(self):
        row = self._inspect()
        if row is None:
            return {'state': 'absent'}
        self._owned(row)
        return {'state': 'running' if row['State']['Running'] else 'stopped', 'container_id': row['Id'],
                'container_name': self.name, 'data_directory': str(self.data)}

    def start_existing(self,identifier):
        """Recovery-only: start this exact existing engine, never prepare/create."""
        if not isinstance(identifier,str) or not re.fullmatch('[a-f0-9]{64}',identifier):
            raise DockerPostgresError('原数据库容器ID无效。')
        row=self._inspect(identifier)
        if row is None or row.get('Id')!=identifier:raise DockerPostgresError('原数据库容器不存在，不会创建替代实例。')
        self._owned(row)
        if not row.get('State',{}).get('Running'):self._run(['start',identifier])
        for _ in range(60):
            row=self._inspect(identifier)
            if row is None or row.get('Id')!=identifier:raise DockerPostgresError('原数据库容器在启动核对中消失。')
            self._owned(row)
            if not row.get('State',{}).get('Running'):raise DockerPostgresError('原数据库容器未保持运行。')
            if self._run(['exec',identifier,'pg_isready','-h','127.0.0.1','-U','postgres'],check=False).returncode==0:
                return {'state':'running','container_id':identifier,'container_name':self.name,'data_directory':str(self.data)}
            time.sleep(.5)
        raise DockerPostgresError('原数据库容器就绪超时。')

    def stop(self):
        row = self._inspect()
        if row:
            self._owned(row)
            self._run(['stop', '--time', '15', self.name], timeout=25)

    def stop_existing(self,identifier):
        """Restore a recovery probe's exact engine; never resolve its name anew."""
        if not isinstance(identifier,str) or not re.fullmatch('[a-f0-9]{64}',identifier):
            raise DockerPostgresError('原数据库容器ID无效。')
        row=self._inspect(identifier)
        if row is None or row.get('Id')!=identifier:raise DockerPostgresError('原数据库容器已消失，不会停止替代实例。')
        self._owned(row)
        if row.get('State',{}).get('Running'):self._run(['stop','--time','15',identifier],timeout=25)
        row=self._inspect(identifier)
        if (row is None or row.get('Id')!=identifier or row.get('State',{}).get('Running')
                or row.get('State',{}).get('Status')!='exited'):
            raise DockerPostgresError('原数据库停止结果未能核对。')
        self._owned(row)

    def remove_container(self):
        """Data is always retained; caller separately authorizes resource removal."""
        row = self._inspect()
        if row:
            self._owned(row)
            self._run(['rm', '--force', self.name])
