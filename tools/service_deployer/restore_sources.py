"""Resolve only an original successful root backup. No source service needed.

Admission binds the exact existing ciphertext file; the restore worker must
authenticate its full archive/metadata before any target writes. No decryption,
extraction or potentially large hashing takes place in an RPC admission.
"""
import hashlib
import json
import os
from pathlib import Path
import stat

from .backup_archive import HEADER_LIMIT, MAGIC
from .backup_requests import _identity
from .recovery_resources import _directory
from .secrets_store import DeploymentSecrets
from .storage import _checked_directory
from .state import InstallConflict


class RestoreSources:
    def __init__(self, backups):
        self.backups, self.coordinator, self.store = backups, backups.coordinator, backups.store

    @property
    def max_bytes(self):
        if self.backups.adapter is None:
            raise ValueError('恢复来源没有批准的私有备份策略。')
        return self.backups.adapter.policy['max_bytes']

    @property
    def binding_digest(self):
        # Preserve the exact legacy adapter binding for persisted requests.
        return self.backups.adapter.binding_digest

    def recovery_key(self, document):
        self.verify(document)
        value = self.backups.adapter.key
        if not isinstance(value, bytes) or len(value) != 32:
            raise ValueError('恢复来源的归档密钥无效。')
        return value

    def scope(self, installation_id):
        return self.backups._scope(installation_id)

    def check_admission(self, db, source):
        """Recheck only bounded original metadata inside the queue transaction."""
        original = db.execute('SELECT * FROM backup_request WHERE id=?', [source['source_backup_id']]).fetchone()
        if original is None:
            raise InstallConflict('排队期间来源备份记录消失。')
        original = self.backups._authenticated(original)
        finished = db.execute('''SELECT m.state,b.state AS child FROM maintenance_operation m
            JOIN backup_job b ON b.request_id=m.id WHERE m.id=?''', [source['source_backup_id']]).fetchone()
        installation = self.store._public(db.execute('SELECT * FROM operation WHERE id=?', [original['installation_id']]).fetchone())
        if (finished is None or finished['state'] != 'succeeded' or finished['child'] != 'finished'
                or original['installation_id'] != source['origin_installation_id']
                or original['service_operation_id'] != source['service_backup_id']
                or original['installation_digest'] != source['installation_digest']
                or self.backups.source_release_digest(installation, original) != source['release_digest']):
            raise InstallConflict('排队期间来源备份完成凭据已变化。')

    def _resolve(self, source_backup_id):
        row = self.backups._record(_identity(source_backup_id))
        state = self.backups.journal.get(row['id'])
        if state['state'] != 'succeeded' or state['phase'] != 'complete' or not row['service_operation_id']:
            raise ValueError('恢复来源备份尚未确认完成。')
        service_backup_id = _identity(row['service_operation_id'])
        with self.store._write() as db:
            job = db.execute('SELECT installation_id,state FROM backup_job WHERE request_id=?', [row['id']]).fetchone()
        if job is None or job['state'] != 'finished' or job['installation_id'] != row['installation_id']:
            raise ValueError('恢复来源没有原安装的已完成子任务凭据。')
        operation = self.store.get(row['installation_id'])
        if operation['status'] != 'succeeded' or self.backups._installation_digest(operation) != row['installation_digest']:
            raise ValueError('来源安装或私有备份策略已变化。')
        plan = operation['plan']
        release = self.coordinator.releases.get(self.backups.source_release_digest(operation, row))
        if release is None:
            raise ValueError('来源精确发行物尚未批准。')
        release.revalidate()
        original = DeploymentSecrets(self.store, self.coordinator.key).get('managed:' + plan['instance_id'])
        if original is None or original.get('operation_id') != operation['id']:
            raise ValueError('来源安装的部署归属材料不匹配。')
        root_id = plan['storage']['backup']; sample = self.coordinator.storage.discover(root_id)
        root_identity = {key: getattr(sample, key) for key in ('device', 'inode', 'mount_id')}
        from .storage_reattachment_state import historical_identity_matches
        if not historical_identity_matches(self.coordinator,owner_kind='installation',owner_id=operation['id'],
                contract_hash=hashlib.sha256(json.dumps(plan,sort_keys=True,separators=(',',':')).encode()).hexdigest(),
                role='source',target=root_id,path=str(self.coordinator.storage.roots[root_id]),
                historical=plan['storage_identity'][root_id],actual=root_identity):
            raise ValueError('原备份存储根或挂载已变化。')
        suffix = hashlib.sha256(plan['instance_id'].encode()).hexdigest()[:24]
        parent = self.coordinator.storage.roots[root_id] / ('siteos-cv-backup-' + suffix)
        _directory(parent, {'instance_id': plan['instance_id'], 'owner_id': original['owner_id'], 'purpose': 'backup'}, child='data')
        folder = _checked_directory(parent / 'data' / service_backup_id)
        path = folder / 'backup.scb'
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        try:
            info = os.fstat(fd)
            if (path.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or not len(MAGIC) + 32 < info.st_size <= self.backups.adapter.policy['max_bytes'] + HEADER_LIMIT + 64):
                raise ValueError('来源归档不是独占且符合限额的普通文件。')
        finally:
            os.close(fd)
        identity = {key: getattr(info, 'st_' + key) for key in ('dev', 'ino', 'size', 'mtime_ns', 'ctime_ns', 'mode', 'uid', 'gid')}
        document = {'source_backup_id': row['id'], 'origin_installation_id': operation['id'],
                    'business_instance_id': plan['instance_id'], 'source_deployment_id': plan['instance_id'],
                    'service_backup_id': service_backup_id, 'release_digest': release.digest,
                    'installation_digest': row['installation_digest'], 'archive_identity': identity,
                    'backup_root_identity': root_identity}
        return document, path, operation

    def resolve(self, source_backup_id):
        return self._resolve(source_backup_id)[0]

    def verify(self, document):
        current, path, _ = self._resolve(document['source_backup_id'])
        if current != document:
            raise ValueError('来源归档或原备份关联已变化，未采用替代文件。')
        return path

    def source_paths(self, source_backup_id):
        _, archive, operation = self._resolve(source_backup_id)
        plan = operation['plan']; suffix = hashlib.sha256(plan['instance_id'].encode()).hexdigest()[:24]
        names = {'database': 'siteos-cv-pg-', 'media': 'siteos-cv-media-',
                 'temporary': 'siteos-cv-temporary-', 'backup': 'siteos-cv-backup-'}
        return [self.coordinator.storage.roots[plan['storage'][role]] / (prefix + suffix)
                for role, prefix in names.items() if role in plan['storage']] + [
                    self.store.root / ('service-' + suffix), archive.parent]
