"""Real durable root queue/leases; native/runtime transport is stubbed here."""
from dataclasses import replace
import hashlib
import importlib.util
import json
import time
import unittest
from unittest.mock import Mock,patch
import uuid

import test_application_versions as version_fixture
import test_upgrade_catalog as catalog_fixture
from tools.service_deployer.backup_state import MaintenanceStore
from tools.service_deployer.state import InstallConflict


class ApplicationUpgradeRequestTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('tools.service_deployer.application_upgrades'),
            'The root upgrade must have an identity-bound durable request before any stop or job')
        from tools.service_deployer.application_upgrades import ApplicationUpgradeRequests
        self.Queue=ApplicationUpgradeRequests
        self.v=version_fixture.ApplicationVersionsTests('test_original_enrollment_is_idempotent_and_does_not_mutate_installation_history')
        self.v.setUp();self.addCleanup(self.v.doCleanups)
        self.c=catalog_fixture.UpgradeCatalogTests('test_admission_and_public_catalog_bind_current_release_image_and_fixed_driver')
        self.c.setUp();self.addCleanup(self.c.doCleanups)
        root=MaintenanceStore(self.v.store).create('restore','original-restore',{'instance_id':self.v.base.business_instance_id})
        with self.v.store._write() as db:
            db.execute("UPDATE maintenance_operation SET state='awaiting_cutover',phase='local_ready',epoch=3 WHERE id=?",[root['id']])
        self.v.base=replace(self.v.base,restore_id=root['id'],release_digest=self.c.before.digest,
            image_id=self.c.runtimes[self.c.before.digest].image_id)
        self.head=self.v.seed();self.authorize=Mock()
        self.backend=Mock();self.backend.execute.side_effect=self.execute
        self.queue=self.Queue(self.v.coordinator,self.c.catalog,authorize=self.authorize,backend=self.backend)
        self.values={'request_key':str(uuid.uuid4()),'deployment_id':self.v.base.deployment_id,
            'target_release':self.c.after.digest,'expected_head':self.head['fingerprint'],
            'actor_digest':'a'*64,'session_digest':'b'*64,'confirmation':'UPGRADE APPLICATION ONLY'}

    def submit(self,**changes):return self.queue.submit(**{**self.values,**changes})
    def get(self,identity):return self.queue.get(identity,actor_digest='a'*64,session_digest='b'*64)

    def execute(self,execution):
        execution.begin()
        return self.complete(execution)

    def complete(self,execution):
        self.backup(execution)
        head=execution.original;transition=execution.transition
        execution.intent('old_application',{'container_id':head.container_id,'image_id':head.image_id})
        execution.stopped({'container_id':head.container_id,'stopped':True})
        driver=self.c.catalog.driver(execution.approval)[1]
        execution.intent('database',{'name':'siteos-cv-job-'+hashlib.sha256((transition.request_id+':transition_release').encode()).hexdigest()[:24],
            'image_id':driver.image_id,'transition_hash':hashlib.sha256(transition.document()).hexdigest()})
        execution.observe('database','7'*64)
        receipt={'request_id':transition.request_id,'installation_id':transition.installation_id,
            'instance_id':transition.instance_id,'release_digest':transition.to_release,'epoch':transition.to_epoch,
            'fingerprint':hashlib.sha256(transition.document()).hexdigest(),'replayed':False}
        execution.native_result(receipt)
        execution.intent('new_application',{'name':'siteos-cv-app-'+hashlib.sha256(head.deployment_id.encode()).hexdigest()[:24]+
            '-g'+hashlib.sha256(transition.request_id.encode()).hexdigest()[:20],
            'image_id':execution.approval.to_image,'release_digest':transition.to_release,
            'generation_id':transition.request_id,'environment_hash':'9'*64})
        execution.observe('new_application','8'*64)
        return execution.publish({'status':'ready','instance_id':head.business_instance_id,'release_digest':transition.to_release})

    def backup(self,execution):
        original=execution.original
        capacity=execution.queue._capacity_document(execution.queue._record(execution.row['id']))
        execution.intent('backup',{'name':'siteos-cv-backup-'+uuid.UUID(execution.row['id']).hex[:24],
            'image_id':original.image_id,'release_digest':original.release_digest,
            'head_fingerprint':execution.row['expected_head'],'max_bytes':1024**2,
            'storage_hash':'1'*64,'capacity_hash':capacity['capacity_hash'] if capacity else '2'*64})
        execution.observe('backup','6'*64)
        execution.backed_up({'request_id':execution.row['id'],'deployment_id':original.deployment_id,
            'instance_id':original.business_instance_id,'release_digest':original.release_digest,
            'head_fingerprint':execution.row['expected_head'],'native_epoch':original.pg_epoch,
            'service_operation_id':str(uuid.uuid4()),'archive_sha256':'3'*64,'manifest_sha256':'4'*64,'archive_bytes':4096})

    def test_old_app_stop_requires_an_authenticated_current_deployment_backup(self):
        self.submit()
        def gated(execution):
            execution.begin();original=execution.original
            with self.assertRaises(ValueError):
                execution.intent('old_application',{'container_id':original.container_id,'image_id':original.image_id})
            raise ValueError('backup prerequisite missing')
        self.backend.execute.side_effect=gated
        done=self.queue.run_next()
        self.assertEqual(done['status'],'needs_recovery')
        with self.v.store._write() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM application_upgrade_step').fetchone()[0],0)

    def test_submit_is_idempotent_identity_bound_and_never_runs_on_read(self):
        first=self.submit();self.assertEqual(first['status'],'queued')
        self.assertEqual(self.submit()['id'],first['id']);self.backend.execute.assert_not_called()
        self.assertEqual(self.get(first['id'])['status'],'queued');self.backend.execute.assert_not_called()
        for changes in ({'session_digest':'c'*64},{'expected_head':'c'*64},{'confirmation':'UPGRADE EVERYTHING'},
                {'target_release':'c'*64}):
            with self.subTest(changes=list(changes)),self.assertRaises(ValueError):self.submit(**changes)
        with self.assertRaises(ValueError):self.submit(request_key=str(uuid.uuid4()))

    def test_worker_publishes_new_generation_and_terminal_state_atomically(self):
        queued=self.submit();result=self.queue.run_next()
        self.assertEqual((result['id'],result['status']),(queued['id'],'succeeded'))
        current=self.v.versions.head(self.v.base.deployment_id)
        self.assertEqual(current['version']['release_digest'],self.c.after.digest)
        self.assertEqual(current['version']['container_id'],'8'*64)
        self.assertEqual((current['version']['root_epoch'],current['version']['pg_epoch']),(4,2))
        with self.v.store._write() as db:
            root=db.execute('SELECT state,phase,epoch FROM maintenance_operation WHERE id=?',[self.v.base.restore_id]).fetchone()
        self.assertEqual(tuple(root),('awaiting_cutover','local_ready',4))
        self.assertEqual(self.v.versions.history(self.v.base.deployment_id)[0],self.head)
        self.assertIsNone(self.queue.run_next())

    def test_preflight_failure_expiry_and_revocation_do_not_stop_or_claim_the_old_root(self):
        queued=self.submit();self.backend.execute.side_effect=ValueError('private-upgrade-canary')
        result=self.queue.run_next();self.assertEqual(result['status'],'failed')
        self.assertNotIn('canary',json.dumps(result));self.assertEqual(self.v.versions.head(self.v.base.deployment_id),self.head)
        with self.v.store._write() as db:
            self.assertEqual(tuple(db.execute('SELECT state,phase,epoch FROM maintenance_operation WHERE id=?',[self.v.base.restore_id]).fetchone()),
                ('awaiting_cutover','local_ready',3))
        queued=self.submit(request_key=str(uuid.uuid4()))
        self.authorize.side_effect=InstallConflict('revoked')
        self.assertEqual(self.queue.run_next()['status'],'failed')
        self.authorize.side_effect=None
        queued=self.submit(request_key=str(uuid.uuid4()))
        with patch('tools.service_deployer.application_upgrades.time.time',return_value=time.time()+400):
            self.assertEqual(self.queue.run_next()['error_code'],'request_expired')

    def test_failure_after_claim_preserves_old_head_resources_and_requires_original_inspection(self):
        queued=self.submit()
        def lost(execution):
            execution.begin();self.backup(execution)
            execution.intent('old_application',{'container_id':execution.original.container_id,'image_id':execution.original.image_id})
            raise OSError('lost stop reply')
        self.backend.execute.side_effect=lost
        result=self.queue.run_next();self.assertEqual(result['status'],'needs_recovery')
        self.assertEqual(self.v.versions.head(self.v.base.deployment_id),self.head)
        with self.assertRaises(ValueError):self.submit(request_key=str(uuid.uuid4()))
        self.assertEqual(self.submit()['id'],queued['id'])

    def test_interrupted_controller_fences_old_executor_without_rerunning_a_child(self):
        self.submit();retained=[]
        def interrupted(execution):
            execution.begin();retained.append(execution)
            self.assertEqual(self.queue.interrupt_running(),1)
            with self.assertRaises(InstallConflict):execution.check()
            raise OSError('controller ended')
        self.backend.execute.side_effect=interrupted
        self.assertEqual(self.queue.run_next()['status'],'needs_recovery')
        self.backend.execute.assert_called_once();self.assertIsNone(self.queue.run_next())
        self.assertEqual(self.v.versions.head(self.v.base.deployment_id),self.head)

    def test_changed_native_receipt_health_or_unregistered_child_cannot_publish(self):
        self.submit()
        def wrong(execution):
            execution.begin()
            with self.assertRaises(ValueError):execution.observe('new_application','8'*64)
            with self.assertRaises(ValueError):execution.native_result({'epoch':2})
            with self.assertRaises(ValueError):execution.publish({'status':'ready'})
            raise ValueError('invalid evidence')
        self.backend.execute.side_effect=wrong
        self.assertEqual(self.queue.run_next()['status'],'needs_recovery')
        self.assertEqual(len(self.v.versions.history(self.v.base.deployment_id)),1)

    def test_same_transaction_persistence_failure_cannot_mark_success_or_move_head(self):
        self.submit()
        with self.v.store._write() as db:
            db.execute("""CREATE TRIGGER synthetic_upgrade_publish_failure BEFORE UPDATE ON application_version_head
                BEGIN SELECT RAISE(ABORT,'synthetic head failure'); END""")
        result=self.queue.run_next();self.assertEqual(result['status'],'needs_recovery')
        self.assertEqual(self.v.versions.head(self.v.base.deployment_id),self.head)
        with self.v.store._write() as db:db.execute('DROP TRIGGER synthetic_upgrade_publish_failure')

    def test_new_authorized_session_reads_history_without_rewriting_creation_authority(self):
        queued=self.submit()
        self.assertTrue(callable(getattr(self.queue,'records',None)),
            'Deployment administrators must be able to review original upgrades after logging in again')
        with self.v.store._write() as db:
            before=dict(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[queued['id']]).fetchone())
        binding={'actor_digest':'c'*64,'session_digest':'d'*64}
        with self.assertRaises(ValueError):self.queue.get(queued['id'],**binding)
        listed=self.queue.records(self.v.base.deployment_id,cursor=None,**binding)
        self.assertEqual([item['id'] for item in listed['items']],[queued['id']])
        read=self.queue.record(queued['id'],self.v.base.deployment_id,**binding)
        self.assertFalse(read['origin_current_session'])
        self.assertNotIn('actor_hash',read);self.assertNotIn('session_hash',read)
        self.backend.execute.assert_not_called()
        with self.v.store._write() as db:
            self.assertEqual(dict(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[queued['id']]).fetchone()),before)
        self.authorize.side_effect=InstallConflict('no deployment permission')
        with self.assertRaises(ValueError):self.queue.records(self.v.base.deployment_id,cursor=None,**binding)
