"""Installed managed-PG backup adapter. Only deployment-private policy supplies keys.

Uses the already signed packaged service_backup CLI and actual installation
resources. Neither HTTP request nor the business process chooses commands,
images, host paths or recovery keys. Restore/cutover is deliberately separate.
"""
import hashlib
import hmac
import json
import os
from pathlib import Path
import stat
import time
import uuid

from .control_files import file_bytes
from .release import PG_BACKUP_CLIENT_CAPABILITY
from .state import InstallConflict
from .storage import _checked_directory


def validate_backup_policy(value):
    if (not isinstance(value, dict) or set(value) != {'key_file', 'max_bytes'}
            or not isinstance(value['key_file'], str) or not Path(value['key_file']).is_absolute()
            or any(char in value['key_file'] for char in '\x00\r\n,')
            or type(value['max_bytes']) is not int or not 1024**2 <= value['max_bytes'] <= 1024**4):
        raise ValueError('备份策略需要独立私有密钥引用与明确容量上限。')
    return dict(value)


class ManagedBackupAdapter:
    def __init__(self, coordinator, targets, policy, *, catalog=None):
        self.coordinator, self.store, self.targets = coordinator, coordinator.store, dict(targets)
        self.catalog = catalog
        self.policy = validate_backup_policy(policy)
        self.key = file_bytes(self.policy['key_file'], private=True, limit=32)
        if len(self.key) != 32:
            raise ValueError('独立备份恢复密钥必须是32字节。')
        from .backup_capacity import BackupCapacity
        self.capacity=BackupCapacity(coordinator,self.policy['max_bytes']) if coordinator.capacity is not None else None
        binding = {**self.policy, 'key_fingerprint': hashlib.sha256(self.key).hexdigest(),
                   'capacity':self.capacity.binding() if self.capacity is not None else None}
        self.binding_digest = hmac.digest(coordinator.key, b'backup-adapter-v1\0' + json.dumps(
            binding, sort_keys=True, separators=(',', ':')).encode(), 'sha256').hex()
        with self.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS backup_job (
                request_id TEXT PRIMARY KEY, installation_id TEXT NOT NULL,
                job_name TEXT NOT NULL UNIQUE, contract_hash TEXT NOT NULL,
                container_id TEXT, state TEXT NOT NULL, created_at REAL NOT NULL)''')

    def supported(self, operation, release):
        target = self.targets.get(operation['plan'].get('database_connection'), {})
        return (self.capacity is not None and not self.capacity.ledger.summary().get('reconciliation_required')
                and operation['plan'].get('database_mode') == 'managed' and target.get('kind') == 'managed'
                and isinstance(target.get('image_contract'), dict)
                and PG_BACKUP_CLIENT_CAPABILITY in release.capabilities
                and {'backup', 'temporary'} <= set(operation['plan'].get('storage', {})))

    def _published_source(self, operation, db):
        if self.catalog is None:
            return None
        from .application_versions import ApplicationVersion, ApplicationVersions
        deployment = operation['plan']['instance_id']
        version_tables = {row[0] for row in db.execute('''SELECT name FROM sqlite_master WHERE type='table'
            AND name IN ('application_version','application_version_head')''')}
        if not version_tables:
            return None
        if len(version_tables) != 2:
            raise InstallConflict('应用版本台账不完整，未采用原安装替代。')
        versions = ApplicationVersions(self.coordinator, readonly=True)
        history, _ = versions._history(db, deployment)
        if not history:
            return None
        head = history[-1]
        initial = history[0]['version']
        version = ApplicationVersion(**head['version'])
        if (version.restore_id is not None or version.installation_id != operation['id']
                or version.business_instance_id != deployment
                or initial['release_digest'] != operation['plan']['release_digest']):
            raise InstallConflict('当前应用不属于原受管安装，无法使用其备份策略。')
        if version.sequence == 0:
            return None
        release, runtime = self.catalog._pair(version.release_digest)
        if runtime.image_id != version.image_id or PG_BACKUP_CLIENT_CAPABILITY not in release.capabilities:
            raise InstallConflict('当前应用缺少精确批准的包内备份能力。')
        return version, {'head_fingerprint': head['fingerprint'], 'release_digest': version.release_digest}

    def source_version(self, operation, db):
        current = self._published_source(operation, db)
        return current[1] if current else None

    def _backup_directory(self, backend, operation, installation):
        from .recovery_resources import _directory
        target = operation['plan']['storage']['backup']
        snapshot = backend.storage.discover(target)
        identity = {'device': snapshot.device, 'inode': snapshot.inode, 'mount_id': snapshot.mount_id}
        from .storage_reattachment_state import historical_identity_matches
        if not historical_identity_matches(self.coordinator,owner_kind='installation',owner_id=operation['id'],
                contract_hash=hashlib.sha256(json.dumps(operation['plan'],sort_keys=True,separators=(',',':')).encode()).hexdigest(),
                role='source',target=target,path=str(backend.storage.roots[target]),
                historical=operation['plan']['storage_identity'][target],actual=identity):
            raise InstallConflict('备份存储挂载与原安装选择不同。')
        suffix = hashlib.sha256(operation['plan']['instance_id'].encode()).hexdigest()[:24]
        parent = backend.storage.roots[target] / ('siteos-cv-backup-' + suffix)
        marker = {'instance_id': operation['plan']['instance_id'], 'owner_id': installation['owner_id'], 'purpose': 'backup'}
        try:
            parent.mkdir(mode=0o700)
        except FileExistsError:
            row = _directory(parent, marker, child='data')
            if row['status'] != 'present':
                raise InstallConflict('原备份目录不完整，不会覆盖或重建。')
        else:
            with (parent / 'owner.json').open('xb') as stream:
                stream.write(json.dumps(marker, sort_keys=True).encode())
                stream.flush(); os.fsync(stream.fileno())
            (parent / 'owner.json').chmod(0o600)
            (parent / 'data').mkdir(mode=0o700)
            os.chown(parent / 'data', 10001, 10001)
            from .backup_archive import sync_directory
            sync_directory(parent)
            sync_directory(parent.parent)
        data = parent / 'data'
        _checked_directory(data)
        row = data.stat()
        if row.st_uid != 10001 or row.st_gid != 10001 or stat.S_IMODE(row.st_mode) != 0o700:
            raise InstallConflict('备份数据目录的私有服务身份或权限已变化。')
        return data

    def _backend(self, operation, request_id, permit):
        permit.check(self.store)
        if os.name != 'posix' or os.geteuid() != 0 or str(uuid.UUID(request_id)) != request_id:
            raise InstallConflict('实际受管备份要求原Linux部署管理员执行身份。')
        release = self.coordinator.releases.get(operation['plan']['release_digest'])
        if release is None or not self.supported(operation, release):
            raise InstallConflict('原安装缺少正式包内备份能力或批准适配器。')
        original = self.store.get(operation['id'])
        if original != operation or original['status'] != 'succeeded':
            raise InstallConflict('原安装已变化，未执行备份。')
        initialization = self.coordinator.private_initialization(operation)
        backend = self.coordinator.backend_factory(operation, initialization)
        return release, backend

    def _contract_hash(self, operation, request_id, name, snapshot):
        contract = {'request_id': request_id, 'installation_id': operation['id'], 'name': name,
            'snapshot': snapshot, 'adapter': self.binding_digest}
        return hmac.digest(self.coordinator.key, json.dumps(contract, sort_keys=True,
            separators=(',', ':')).encode(), 'sha256').hex()

    def _components(self, operation, release, backend, source, *, permit, extra_container_ids=()):
        if source is None:
            from .recovery_resources import load_installed_components
            snapshot, components = load_installed_components(backend, operation, release,
                coordinator=self.coordinator, **({'extra_container_ids': extra_container_ids} if extra_container_ids else {}))
            return release, snapshot, components
        with self.store._write() as db:
            published = self._published_source(operation, db)
        if published is None or published[1] != source:
            raise InstallConflict('备份绑定的发布版本已变化，未采用其他运行包。')
        from .current_installed_application import current_installed_components
        version = published[0]
        current = current_installed_components(self.coordinator, self.catalog, version, permit=permit,
            extra_container_ids=extra_container_ids)
        service = current.service
        snapshot = {'published_source': source, 'database_id': current.database_id,
                    'origin': current.origin.target}
        components = {'installation': {'owner_id': service.labels['siteos.conversations.owner']},
                      'service': service, 'environments': (None, current.environments['runtime'], current.environments['migration'])}
        return service.release, snapshot, components

    def create(self, operation, request_id, *, permit, source=None):
        release, backend = self._backend(operation, request_id, permit)
        release, snapshot, components = self._components(operation, release, backend, source, permit=permit)
        permit.check(self.store)
        if self.capacity is None:raise InstallConflict('共享备份容量尚未配置，未写入。')
        name = 'siteos-cv-backup-' + uuid.UUID(request_id).hex[:24]
        contract_hash = self._contract_hash(operation, request_id, name, snapshot)
        with self.store._write() as db:
            if db.execute('SELECT 1 FROM backup_job WHERE request_id=?', [request_id]).fetchone():
                raise InstallConflict('原备份子进程可能已执行，必须核对原任务，不能重新创建。')
            db.execute("INSERT INTO backup_job VALUES(?,?,?,?,NULL,'capacity_pending',?)",
                [request_id, operation['id'], name, contract_hash, time.time()])
        hold=self.capacity.reserve(operation,request_id,permit)
        return self._create_admitted(operation,request_id,release,backend,components,contract_hash,permit,hold)

    def _create_admitted(self,operation,request_id,release,backend,components,contract_hash,permit,hold):
        # Persist the transition BEFORE any task directory, key or container.
        # Only capacity_pending proves that this original request has not begun
        # storage mutation. Unknown intent/created work is never recreated here.
        permit.check(self.store);hold.check()
        with self.store._write() as db:
            changed=db.execute("UPDATE backup_job SET state='intent' WHERE request_id=? AND state='capacity_pending' AND container_id IS NULL",
                               [request_id]).rowcount
            if changed!=1:raise InstallConflict('原备份已经开始准备，不能按尚未写入重新创建。')
        data = self._backup_directory(backend, operation, components['installation'])
        private = self.store.root / ('backup-job-' + request_id)
        private.mkdir(mode=0o700, exist_ok=False)
        key_file = private / 'recovery.key'
        with key_file.open('xb') as stream:
            stream.write(self.key); stream.flush(); os.fsync(stream.fileno())
        os.chown(key_file, 10001, 10001)
        key_file.chmod(0o400)
        from .backup_job import BackupJob
        job = BackupJob(components['service'], data, key_file, request_id,
                        contract_hash, self.policy['max_bytes'])
        return self._execute(operation, request_id, release, job, components['environments'][2], permit,hold)

    def _execute(self, operation, request_id, release, job, environment, permit,hold, *, existing_id=None):
        expected_state = 'inspect_required' if existing_id else 'intent'
        def created(identity):
            permit.check(self.store)
            with self.store._write() as db:
                changed = db.execute("""UPDATE backup_job SET container_id=?,state='created'
                    WHERE request_id=? AND state=? AND (container_id IS NULL OR container_id=?)""",
                                     [identity, request_id, expected_state, identity]).rowcount
                if changed != 1:
                    raise InstallConflict('原备份容器身份记录已变化，未启动。')
            hold.check()
        try:
            hold.check()
            if existing_id:
                result = job.start_created(environment, existing_id, on_created=created)
            else:
                result = job.run(environment, on_created=created)
            permit.check(self.store)
            row = job.inspected()
            with self.store._write() as db:
                changed = db.execute("UPDATE backup_job SET state='finished' WHERE request_id=? AND state='created' AND container_id=?",
                                     [request_id, row['Id']]).rowcount
                if changed != 1:
                    raise InstallConflict('原备份子任务代次或身份已变化。')
            job.remove_finished(row['Id'])
            job.key_file.unlink()
            hold.complete()
        except Exception:
            # The source service/PG is never stopped here. Preserve any job,
            # copy of its private recovery key, archive and freeze for inspection.
            with self.store._write() as db:
                db.execute("UPDATE backup_job SET state='inspect_required' WHERE request_id=? AND state!='finished'", [request_id])
            raise InstallConflict('备份子任务结果未确认；原任务和私有材料已保留。') from None
        return {'request_id': request_id, 'instance_id': operation['plan']['instance_id'],
                'release_digest': release.digest, 'operation': result}

    def resume_created(self, operation, request_id, *, permit, on_ready, source=None):
        """Continue only proven never-started work under the original request.

        A capacity_pending record proves no task storage mutation began, so its
        first child may be created after admission. A created child must retain
        its exact ID. Unknown/started/exited jobs are never replaced or rerun.
        """
        release, backend = self._backend(operation, request_id, permit)
        with self.store._write() as db:
            record = db.execute('SELECT * FROM backup_job WHERE request_id=?', [request_id]).fetchone()
        if (record is None or record['installation_id'] != operation['id']
                or record['state'] not in ('inspect_required','capacity_pending')):
            raise InstallConflict('原备份子任务没有可核对的创建记录。')
        from .docker_control import DockerControl
        probe = DockerControl(); probe.runner = backend.runner
        candidate = probe._inspect(record['job_name'])
        if record['state']=='capacity_pending':
            if candidate is not None or record['container_id'] is not None:
                raise InstallConflict('容量等待任务已有未知容器，不能视为尚未开始。')
            release,snapshot,components=self._components(operation,release,backend,source,permit=permit)
            expected=self._contract_hash(operation,request_id,record['job_name'],snapshot)
            if not hmac.compare_digest(expected,record['contract_hash']):
                raise InstallConflict('原容量等待任务的资源或策略已变化。')
            permit.check(self.store);on_ready()
            if self.capacity is None:raise InstallConflict('共享备份容量尚未配置。')
            hold=self.capacity.reserve(operation,request_id,permit)
            return self._create_admitted(operation,request_id,release,backend,components,expected,permit,hold)
        if (candidate is None or not isinstance(candidate.get('Id'), str)
                or record['container_id'] not in (None, candidate['Id'])):
            raise InstallConflict('原备份容器不存在或身份已变化。')
        release, snapshot, components = self._components(operation, release, backend, source, permit=permit,
            extra_container_ids=(candidate['Id'],))
        expected = self._contract_hash(operation, request_id, record['job_name'], snapshot)
        if not hmac.compare_digest(expected, record['contract_hash']):
            raise InstallConflict('原安装资源或备份合同已变化，未采用新的参数继续。')
        suffix = hashlib.sha256(operation['plan']['instance_id'].encode()).hexdigest()[:24]
        parent = backend.storage.roots[operation['plan']['storage']['backup']] / ('siteos-cv-backup-' + suffix)
        if not (parent / 'data').is_dir():
            raise InstallConflict('原备份目录缺失，不重新创建恢复现场。')
        data = self._backup_directory(backend, operation, components['installation'])
        key_file = self.store.root / ('backup-job-' + request_id) / 'recovery.key'
        if not hmac.compare_digest(file_bytes(key_file, limit=32), self.key):
            raise InstallConflict('原备份密钥副本与原批准策略不同。')
        from .backup_job import BackupJob
        job = BackupJob(components['service'], data, key_file, request_id, expected, self.policy['max_bytes'])
        job.environment = dict(components['environments'][2])
        checked = job.inspected(allow_created=True)
        if (checked['Id'] != candidate['Id'] or checked['State']['Status'] != 'created'
                or checked['State'].get('StartedAt') != '0001-01-01T00:00:00Z'):
            raise InstallConflict('原任务不能证明从未启动，未自动重发备份命令。')
        permit.check(self.store)
        on_ready()
        if self.capacity is None:raise InstallConflict('共享备份容量尚未配置，未继续原任务。')
        hold=self.capacity.reserve(operation,request_id,permit)
        return self._execute(operation, request_id, release, job, components['environments'][2], permit,hold,
                             existing_id=checked['Id'])
