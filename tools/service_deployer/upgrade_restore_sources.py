"""Restore a published generation's retained backup into an independent target.

Both coordinators are private approved deployment configuration, never RPC
paths. The source is a closed authenticated backup from published history;
no source app, Docker socket, new backup or fabricated legacy receipt is used.
The destination owns its own restore journal, capacity and execution lease.
"""
import hashlib
import hmac
import json
from pathlib import Path
import stat

from .application_versions import ApplicationVersion
from .backup_archive import HEADER_LIMIT, MAGIC
from .backup_requests import _encoded, _identity
from .execution_resources import directory_identity
from .retained_upgrades import _Records, _snapshot, _retained_key, _archive_digest
from .restore_targets import _trusted_root
from .state import InstallConflict
from .storage import _checked_directory
from .upgrade_backup import read_backup_receipt


class UpgradeRestoreSources:
    def __init__(self, coordinator, source_coordinator, deployment_id, *, max_bytes):
        if (coordinator.store.path.resolve() == source_coordinator.store.path.resolve()
                or type(max_bytes) is not int or not 1024**2 <= max_bytes <= 1024**4):
            raise ValueError('当前版本备份需要独立目标控制日志和有界恢复策略。')
        # Validate the exact privately approved source identity now; no queue or
        # resource is created. Later calls authenticate its immutable history.
        from .restore_contract import _instance
        if not _instance(deployment_id):raise ValueError('当前备份来源部署无效。')
        self.coordinator, self.store = coordinator, coordinator.store
        self.source, self.deployment_id, self.max_bytes = source_coordinator, deployment_id, max_bytes
        self._reader = _Records(source_coordinator, None)
        self.binding_digest = hmac.digest(coordinator.key, b'published-backup-source-v1\0' + _encoded({
            'source_root':str(source_coordinator.store.root), 'source_key':hashlib.sha256(source_coordinator.key).hexdigest(),
            'deployment_id':deployment_id, 'max_bytes':max_bytes}), 'sha256').hex()

    def _history_available(self):
        with self.source.store._write() as db:
            tables={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {'application_version','application_version_head','application_upgrade_request','application_upgrade_step'}<=tables

    def reference(self):
        from .control_protocol import restore_reference
        if not self._history_available():return None
        history,_,_=_snapshot(self._reader,self.deployment_id)
        if not history:return None
        original=history[0]['version']
        return restore_reference({'kind':'published_upgrade_backup_v1','installation_id':original['installation_id'],
            'business_instance_id':original['business_instance_id'],'source_deployment_id':self.deployment_id})

    def _metadata(self, identity):
        identity = _identity(identity)
        if not self._history_available():raise InstallConflict('来源尚无已发布备份记录。')
        history, _, records = _snapshot(self._reader, self.deployment_id)
        from .retained_compensations import CompensationHistory
        for index, record in enumerate(records, 1):
            compensated=isinstance(record,CompensationHistory)
            if compensated:parent,steps=record.parent,record.original_steps
            else:parent,steps,_,_,_=record
            if parent['id'] != identity:continue
            old = ApplicationVersion(**history[index-1]['version']);new = ApplicationVersion(**history[index]['version'])
            expected = {'head_fingerprint':history[index]['fingerprint'],'container_id':new.container_id,
                'release_digest':new.release_digest,'pg_epoch':new.pg_epoch,'root_epoch':new.root_epoch}
            # A compensation publishes a different, authenticated generation;
            # the failed target request must remain failed. Its pre-transition
            # backup is eligible by that publication, never by a forged success
            # on the original request. _snapshot authenticated the complete
            # two-transition bridge and immutable publication material.
            completed=(parent['status']=='needs_recovery' and parent['phase']=='inspection_required'
                and record.publication['original_id']==identity
                and record.publication['published_head']==history[index]['fingerprint']) if compensated else (
                parent['status']=='succeeded' and parent['phase']=='complete'
                and self._reader._public(parent)['result']==expected)
            if (not completed or parent['token_hash'] is not None
                    or parent['deployment_id'] != self.deployment_id or parent['expected_head'] != history[index-1]['fingerprint']):
                raise InstallConflict('来源没有对应的已发布原任务，未采用未完成备份。')
            backup=steps['backup'];proof=backup['result'];contract=backup['contract']
            capacity=self._reader._capacity_document(parent)
            if (capacity is None or proof is None or backup['container_id'] is None
                    or type(contract.get('max_bytes')) is not int or not 1024**2 <= contract['max_bytes'] <= self.max_bytes
                    or contract != {'name':'siteos-cv-backup-'+identity.replace('-','')[:24],
                        'image_id':old.image_id,'release_digest':old.release_digest,'head_fingerprint':history[index-1]['fingerprint'],
                        'max_bytes':contract['max_bytes'],'storage_hash':contract.get('storage_hash'),
                        'capacity_hash':capacity['capacity_hash']}
                    or any(proof.get(key) != value for key,value in {'request_id':identity,'deployment_id':self.deployment_id,
                        'instance_id':old.business_instance_id,'release_digest':old.release_digest,
                        'head_fingerprint':history[index-1]['fingerprint'],'native_epoch':old.pg_epoch}.items())):
                raise InstallConflict('来源备份与原版本、原任务或峰值合同不符。')
            _identity(proof['service_operation_id'])
            release=self.coordinator.releases.get(old.release_digest)
            if release is None:raise InstallConflict('恢复目标尚未批准来源精确发行物。')
            release.revalidate()
            return old,parent,backup,capacity,proof
        raise InstallConflict('此部署没有对应的已发布备份来源。')

    def _resolve(self, identity):
        old,parent,backup,capacity,proof=self._metadata(identity)
        root=capacity['plan']['roots']['backup'];path=Path(root['path'])
        _trusted_root(path);_checked_directory(path)
        from .storage_reattachment_state import historical_identity_matches
        if root.get('path')!=str(path) or not historical_identity_matches(self.source,owner_kind='backup',
                owner_id=parent['id'],contract_hash=hashlib.sha256(json.dumps(capacity['plan'],sort_keys=True,separators=(',',':')).encode()).hexdigest(),
                role='backup',target='backup',path=str(path),deployment_id=self.deployment_id,
                historical={k:root[k] for k in ('device','inode','mount_id')},actual=directory_identity(path)):
            raise InstallConflict('来源原备份存储根发生变化。')
        data=path/('siteos-cv-upgrade-backup-'+hashlib.sha256(self.deployment_id.encode()).hexdigest()[:24])/'data'
        _checked_directory(data);folder=_checked_directory(data/proof['service_operation_id'])
        archive=folder/'backup.scb';info=archive.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not len(MAGIC)+32 < info.st_size <= backup['contract']['max_bytes']+HEADER_LIMIT+64
                or info.st_size != proof['archive_bytes']):
            raise InstallConflict('来源归档不是原任务的限额内独占文件。')
        key_file=self.source.store.root/('upgrade-backup-'+parent['id'])/'recovery.key'
        key=_retained_key(key_file)
        identity={name:getattr(info,'st_'+name) for name in ('dev','ino','size','mtime_ns','ctime_ns','mode','uid','gid')}
        snapshot={'sequence':old.sequence,'generation_id':old.generation_id,'head_fingerprint':parent['expected_head'],
            'native_epoch':old.pg_epoch,'request_hash':parent['input_hash'],'backup_contract_hash':backup['contract_hash'],
            'backup_proof_hash':hashlib.sha256(_encoded(proof)).hexdigest(),
            'key_fingerprint':hashlib.sha256(key).hexdigest(),'max_bytes':backup['contract']['max_bytes']}
        document={'source_kind':'published_upgrade_backup_v1','source_backup_id':parent['id'],
            'origin_installation_id':old.installation_id,'business_instance_id':old.business_instance_id,
            'source_deployment_id':old.deployment_id,'service_backup_id':proof['service_operation_id'],
            'release_digest':old.release_digest,'archive_identity':identity,'backup_root_identity':directory_identity(path),
            'snapshot':snapshot}
        return document,archive,key,data,old,proof

    def resolve(self, source_backup_id):return self._resolve(source_backup_id)[0]

    def verify(self, document):
        current,archive,key,data,old,proof=self._resolve(document['source_backup_id'])
        if current != document:raise InstallConflict('来源归档、原任务或保留密钥已变化。')
        receipt=read_backup_receipt(data,document['source_backup_id'],old,key,document['snapshot']['max_bytes'])
        if receipt['id'] != document['service_backup_id']:
            raise InstallConflict('来源原生备份回执不符。')
        if _archive_digest(archive,document['snapshot']['max_bytes']) != (proof['archive_bytes'],proof['archive_sha256']):
            raise InstallConflict('来源密文与原认证完成摘要不同。')
        if self.resolve(document['source_backup_id']) != document:
            raise InstallConflict('核对期间来源归档变化。')
        return archive

    def recovery_key(self, document):
        current,_,key,_,_,_=self._resolve(document['source_backup_id'])
        if current != document:raise InstallConflict('保留的原归档密钥已变化。')
        return key

    def check_admission(self, db, source):
        # Source and destination have different control stores; never nest a
        # second write transaction on the destination or hash large files here.
        if self.resolve(source['source_backup_id']) != source:
            raise InstallConflict('排队期间来源的原完成记录或物理文件变化。')

    def scope(self, installation_id):
        _identity(installation_id)
        if not self._history_available():raise InstallConflict('来源尚无已发布的原安装引用。')
        history,_,_=_snapshot(self._reader,self.deployment_id)
        if not history or any(row['version']['installation_id'] != installation_id for row in history):
            raise InstallConflict('来源安装不属于批准的原部署。')

    def source_paths(self, source_backup_id):
        document,_,_,data,old,_=self._resolve(source_backup_id)
        paths=[self.source.store.root,data.parent]
        if old.restore_id is not None:
            from .restore_requests import RestoreRequests
            class Reader:
                _hash=RestoreRequests._hash
                _authenticated=RestoreRequests._authenticated
                coordinator=self.source
            with self.source.store._write() as db:
                row=Reader()._authenticated(db.execute('SELECT * FROM restore_request WHERE id=?',[old.restore_id]).fetchone())
            target=json.loads(row['target_doc'])
            if target['deployment_id'] != document['source_deployment_id']:
                raise InstallConflict('原恢复目标与当前来源部署不同。')
            paths.extend(Path(value['path']) for value in target['roots'].values())
        else:
            operation=self.source.store.get(old.installation_id)
            if operation['status'] != 'succeeded' or operation['plan']['instance_id'] != old.business_instance_id:
                raise InstallConflict('普通安装来源的独立目录无法核验。')
            suffix=hashlib.sha256(old.business_instance_id.encode()).hexdigest()[:24]
            names={'database':'siteos-cv-pg-','media':'siteos-cv-media-',
                'temporary':'siteos-cv-temporary-','backup':'siteos-cv-backup-'}
            paths.extend(self.source.storage.roots[operation['plan']['storage'][role]]/(prefix+suffix)
                for role,prefix in names.items() if role in operation['plan']['storage'])
        return paths
