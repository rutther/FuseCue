"""Real root queue/ledger/SQLite/encryption; Docker and PG transports mocked."""
import base64
from contextlib import closing
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import Mock,patch
import uuid

import test_managed_application_upgrade as fixture
import test_upgrade_contract as signed_fixture
from test_upgrade_catalog import LEGACY_UPGRADE_CAPABILITIES
from tools.service_deployer.backup_archive import seal
from tools.service_deployer.capacity import CapacityLedger
from tools.service_deployer.current_restored_application import CurrentRestoredComponents
from tools.service_deployer.storage import StorageRegistry
from tools.service_deployer.upgrade_capacity import UpgradeCapacity
from tools.service_deployer.release import release_document,verify_release

MB=1024**2
ORIGINAL_SIGNED=signed_fixture.UpgradeContractTests.signed


class UpgradeBackupTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('tools.service_deployer.upgrade_backup'))
        from tools.service_deployer.upgrade_backup import UpgradeBackupProducer
        def with_backup_capability(source,name,version,changes=None):
            release=ORIGINAL_SIGNED(source,name,version,changes)
            if 'identity/management/commands/service_backup.py' not in source.files:return release
            body=release_document(release.root,version=version,required_bytes=65536,
                capabilities=LEGACY_UPGRADE_CAPABILITIES)
            return verify_release(release.root,body,source.key.sign(b'SiteOS.Service.Release.v1\0'+body),source.public)
        self.enterContext(patch.object(signed_fixture.UpgradeContractTests,'signed',with_backup_capability))
        self.f=fixture.ManagedApplicationUpgradeTests('test_backup_preparation_is_an_explicit_required_lifecycle_step')
        self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.q=self.f.f.queue;self.root=self.q.store.root;self.original=self.f.f.v.base
        self.ledger=CapacityLedger(self.root/'upgrade-ledger','owned-host',boot_id=str(uuid.uuid4()))
        self.q.coordinator.capacity=self.ledger
        roots={'control':self.root,'ledger':self.ledger.root,'temporary':self.f.old.temporary_root}
        for key in ('database','backup'):
            path=self.root/key;path.mkdir(mode=0o700);roots[key]=path
        self.registry=StorageRegistry(self.original.deployment_id,roots)
        from dataclasses import replace
        discover=StorageRegistry.discover
        self.enterContext(patch.object(StorageRegistry,'discover',lambda registry,key:replace(discover(registry,key),
            free_bytes=900*MB,available_inodes=1000000)))
        self.policy={'max_backup_bytes':8*MB,'database_peak_bytes':32*MB,'temporary_peak_bytes':32*MB,
            'control_peak_bytes':8*MB,'basis':'Synthetic bounded unit contract, not production sizing'}
        self.capacity=UpgradeCapacity(self.q.coordinator,self.policy)
        self.key=self.root/'backup-policy.key';self.key.write_bytes(b'k'*32);self.key.chmod(0o600)
        common={'CONVERSATIONS_DB_NAME':'conv_'+uuid.uuid4().hex[:24],'CONVERSATIONS_DB_HOST':'current-pg',
            'CONVERSATIONS_SECRET_KEY':'synthetic-never-log','CONVERSATIONS_HEALTH_TOKEN':'synthetic-health',
            'CONVERSATIONS_OIDC_SIGNING_KEY_B64':base64.b64encode(b'synthetic-oidc').decode()}
        runtime={**self.f.runtime,**common};migration={**self.f.migration,**common}
        database=Mock();database.name='current-pg'
        self.context=CurrentRestoredComponents(self.original,None,self.f.old,database,
            '8'*64,{'database':common['CONVERSATIONS_DB_NAME'],'runtime':'runtime','migrator':'migrator'},
            {'runtime':runtime,'migration':migration},{'media':self.f.old.media_root})
        self.producer=UpgradeBackupProducer(self.capacity,self.key)
        self.enterContext(patch.object(self.producer,'_require_root'))
        self.live=self.enterContext(patch.object(self.producer,'_verify_live'))
        self.factory=self.enterContext(patch('tools.service_deployer.upgrade_backup.BackupJob',side_effect=self.job))
        self.native_id=str(uuid.uuid4());self.change=None;self.jobs=[];self.prepared=None;self.fail_reply=False

    def job(self,service,data,key_file,request_id,contract_hash,max_bytes):
        job=Mock();job.service=service;job.data=data;job.key_file=key_file
        job.name='siteos-cv-backup-'+uuid.UUID(request_id).hex[:24]
        job.labels={**service.labels,'siteos.conversations.backup-request':request_id,
            'siteos.conversations.backup-contract':contract_hash}
        job.inspected.return_value={'Id':'9'*64,'State':{'Status':'exited','Running':False,'ExitCode':0}}
        def run(environment,*,on_created):
            job.environment=dict(environment);on_created('9'*64)
            self.materialize(data,request_id,max_bytes)
            if self.fail_reply:raise OSError('unknown fixed-job reply')
            return self.receipt()
        job.run.side_effect=run;self.jobs.append(job);return job

    def receipt(self):return {'id':self.native_id,'kind':'backup','state':'succeeded','phase':'complete','epoch':1,'updated_at':1000.0}

    def materialize(self,data,request_id,maximum):
        state=data/'state';state.mkdir(mode=0o700)
        request_digest=hashlib.sha256(json.dumps({'kind':'backup','installation':self.original.installation_id,
            'release':self.original.release_digest,'root':'/var/lib/conversations/backup','media':'/var/lib/conversations/media',
            'key_fingerprint':hashlib.sha256(b'k'*32).hexdigest(),'extra_keys':{},'max_bytes':maximum},sort_keys=True,separators=(',',':')).encode()).hexdigest()
        with closing(sqlite3.connect(state/'install.sqlite3')) as db, db:
            db.execute('CREATE TABLE maintenance_operation(id TEXT,request_key TEXT,kind TEXT,state TEXT,phase TEXT,epoch INTEGER,updated_at REAL,plan TEXT)')
            db.execute('INSERT INTO maintenance_operation VALUES(?,?,?,?,?,?,?,?)',[self.native_id,request_id,'backup','succeeded','complete',1,1000.,
                json.dumps({'instance_id':self.original.business_instance_id,'request_digest':request_digest})])
        (state/'install.sqlite3').chmod(0o600)
        if os.name=='posix' and os.geteuid()==0:
            os.chown(state,10001,10001);os.chown(state/'install.sqlite3',10001,10001)
        directory=data/self.native_id;directory.mkdir(mode=0o700)
        media=self.f.old.media_root.stat();content=b'new-current-private-attachment'
        name='a'*32+'.blob'
        reference={'id':1,'storage_ref':name,'status':'ready','size_bytes':len(content),'sha256':hashlib.sha256(content).hexdigest()}
        metadata={'backup_id':self.native_id,'instance_id':self.original.business_instance_id,
            'installation_id':self.original.installation_id,'release_digest':self.original.release_digest,
            'volume':{'root_path':'/var/lib/conversations/media','device':media.st_dev,'inode':str(media.st_ino),'references':[reference]}}
        recovery={'schema_version':1,'instance_id':self.original.business_instance_id,'secret_key':'synthetic-never-log',
            'health_token':'synthetic-health','oidc_key':'synthetic-oidc','deployment_keys':{}}
        if self.change=='wrong_volume':metadata['volume']['inode']=str(media.st_ino+1)
        if self.change=='wrong_release':metadata['release_digest']='f'*64
        if self.change=='wrong_keys':recovery['health_token']='different-identity'
        if self.change=='missing_receipt':
            with closing(sqlite3.connect(state/'install.sqlite3')) as db, db:
                db.execute("UPDATE maintenance_operation SET state='needs_recovery'")
        archive=directory/'backup.scb'
        seal(archive,b'k'*32,metadata,{'database.dump':io.BytesIO(b'current synthetic PG dump, no real PG claim'),
            'recovery.json':io.BytesIO(json.dumps(recovery).encode()),'media/'+name:io.BytesIO(content)},max_bytes=maximum)
        if self.change=='ciphertext':
            body=bytearray(archive.read_bytes());body[-25]^=1;archive.write_bytes(body)

    def run_worker(self,*,context=None,twice=False):
        self.f.f.submit();outer=self
        def work(execution):
            execution.begin()
            try:outer.prepared=outer.producer.prepare(execution,context or outer.context,outer.registry)
            except Exception as error:outer.preparation_error=error;raise
            if twice:
                with outer.assertRaises(ValueError):outer.producer.prepare(execution,outer.context,outer.registry)
            raise OSError('intentional test stop after backup; no stop/native/app execution')
        self.q.backend=Mock();self.q.backend.execute.side_effect=work
        return self.q.run_next()

    def test_current_archive_receipt_and_private_keys_are_verified_before_backed_up(self):
        result=self.run_worker(twice=True);self.assertEqual(result['status'],'needs_recovery')
        self.assertIsNotNone(self.prepared,str(getattr(self,'preparation_error','')))
        self.assertEqual(self.prepared.backup_proof['deployment_id'],self.original.deployment_id)
        self.assertEqual(self.prepared.backup_proof['native_epoch'],self.original.pg_epoch)
        self.assertEqual(self.prepared.backup_proof['service_operation_id'],self.native_id)
        self.assertEqual(self.jobs[0].service,self.f.old)
        self.assertEqual(self.jobs[0].environment,self.context.environments['migration'])
        self.assertEqual(self.live.call_count,2)
        self.assertEqual(self.ledger.summary()['active_operations'],1,'A verified backup alone must not release the whole upgrade peak')
        self.assertEqual(self.factory.call_count,1)
        self.assertNotIn('synthetic-never-log',repr(self.prepared))
        with self.q.store._write() as db:
            row=db.execute("SELECT result_doc FROM application_upgrade_step WHERE step='backup'").fetchone()
            self.assertEqual(json.loads(row['result_doc']),self.prepared.backup_proof)

    def test_wrong_physical_source_release_keys_receipt_or_ciphertext_never_publish_proof(self):
        # Each subcase has an independent root/ledger fixture, not replayed state.
        for change in ('wrong_volume','wrong_release','wrong_keys','missing_receipt','ciphertext'):
            child=UpgradeBackupTests('test_current_archive_receipt_and_private_keys_are_verified_before_backed_up')
            child.setUp()
            try:
                child.change=change;result=child.run_worker();self.assertEqual(result['status'],'needs_recovery',change)
                self.assertIsNone(child.prepared,change)
                with child.q.store._write() as db:self.assertIsNone(db.execute("SELECT result_doc FROM application_upgrade_step WHERE step='backup'").fetchone()[0])
                self.assertEqual(child.ledger.summary()['active_operations'],1)
                self.assertTrue(child.jobs[0].key_file.exists())
            finally:child.doCleanups()

    def test_unknown_fixed_job_reply_keeps_original_child_and_capacity(self):
        self.fail_reply=True;result=self.run_worker();self.assertEqual(result['status'],'needs_recovery')
        self.assertIsNone(self.prepared);self.assertEqual(self.factory.call_count,1)
        with self.q.store._write() as db:
            self.assertEqual(db.execute("SELECT container_id FROM application_upgrade_step WHERE step='backup'").fetchone()[0],'9'*64)
        self.assertEqual(self.ledger.summary()['active_operations'],1);self.jobs[0].remove_finished.assert_not_called()

    def test_capacity_rejection_does_not_create_backup_intent_key_or_directory(self):
        from dataclasses import replace
        discover=StorageRegistry.discover
        with patch.object(StorageRegistry,'discover',lambda registry,key:replace(discover(registry,key),free_bytes=MB,available_inodes=1000000)):
            self.assertEqual(self.run_worker()['status'],'needs_recovery')
        self.factory.assert_not_called()
        self.assertEqual(list(self.registry.roots['backup'].iterdir()),[])
        self.assertFalse(any(self.root.glob('upgrade-backup-*')))
        with self.q.store._write() as db:self.assertEqual(db.execute('SELECT count(*) FROM application_upgrade_step').fetchone()[0],0)

    def test_rotated_policy_key_is_rejected_before_capacity_or_private_writes(self):
        self.key.write_bytes(b'z'*32)
        self.assertEqual(self.run_worker()['status'],'needs_recovery')
        self.factory.assert_not_called();self.assertEqual(self.ledger.summary()['active_operations'],0)
        self.assertEqual(list(self.registry.roots['backup'].iterdir()),[])
        with self.q.store._write() as db:self.assertEqual(db.execute('SELECT count(*) FROM application_upgrade_step').fetchone()[0],0)

    def test_other_context_or_migration_database_is_rejected_before_admission(self):
        from dataclasses import replace
        contexts=[replace(self.context,version=replace(self.original,deployment_id='unrelated')),
            replace(self.context,environments={**self.context.environments,'migration':{**self.context.environments['migration'],'CONVERSATIONS_DB_NAME':'wrong'}})]
        for context in contexts:
            with self.subTest(context=context.version.deployment_id):
                # Invalid source contracts are rejected without needing an active mutation.
                from tools.service_deployer.application_upgrades import UpgradeExecution
                with self.assertRaises(ValueError):self.producer._context(Mock(spec=UpgradeExecution,original=self.original),context)
