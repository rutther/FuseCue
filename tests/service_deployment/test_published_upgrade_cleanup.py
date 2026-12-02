"""Actual normal-publication/Root/capacity records, synthetic physical verifier."""
import importlib
import unittest
import uuid
from unittest.mock import Mock,patch

import test_upgrade_cleanup as fixture


class PublishedUpgradeCleanupTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.UpgradeCleanupTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.f.publish();self.q=self.f.q
        cls=importlib.import_module('tools.service_deployer.published_upgrade_cleanup').PublishedUpgradeCleanupRequests
        self.requests=cls(self.q)
        self.original=self.f.original['id'];self.deployment=self.f.original['deployment_id']
        self.binding={'actor_digest':'c'*64,'session_digest':'d'*64}
        self.effects=0
        def execute(execution):
            self.effects+=1
            from tools.service_deployer.upgrade_capacity import UpgradeCapacity
            return UpgradeCapacity.finish_published(self.q,self.original,self.f.f.registry,permit=execution.permit,
                actor_digest=execution.row['actor_hash'],session_digest=execution.row['session_hash'],
                verify_current=lambda version:(execution.check(),self.f.observed(version))[1])
        self.driver=Mock();self.driver.execute.side_effect=execute
        self.requests.driver=self.driver

    def submit(self,key=None):
        cap=self.requests.status(self.original,self.deployment,**self.binding)
        return self.requests.submit(key or str(uuid.uuid4()),self.original,self.deployment,
            expected_epoch=cap['expected_epoch'],confirmation='FINISH PUBLISHED UPGRADE',**self.binding)

    def test_queue_does_not_release_until_worker_and_duplicate_key_keeps_original_request(self):
        key=str(uuid.uuid4());before=self.q.versions.head(self.deployment)
        first=self.submit(key);second=self.submit(key)
        self.assertEqual(first,second);self.assertEqual(first['status'],'queued')
        self.assertEqual(self.f.f.ledger.summary()['active_operations'],1)
        done=self.requests.run_next();self.assertEqual(done['status'],'succeeded')
        self.assertEqual(self.requests.by_key(key,self.original,self.deployment,**self.binding),done)
        self.assertEqual(self.effects,1);self.assertIsNone(self.requests.run_next())
        self.assertEqual(self.q.versions.head(self.deployment),before)
        self.assertEqual(self.f.f.ledger.summary()['active_operations'],0)
        self.assertFalse(self.q._public(self.q._record(self.original))['maintenance_pending'])

    def test_committed_reply_loss_reads_root_receipt_without_running_upgrade_again(self):
        first=self.submit();actual=self.driver.execute.side_effect
        def lost(execution):actual(execution);raise OSError('synthetic reply loss after root completion')
        self.driver.execute.side_effect=lost
        self.assertEqual(self.requests.run_next()['status'],'succeeded')
        self.assertEqual(self.effects,1);self.assertIsNone(self.requests.run_next())
        self.assertEqual(self.requests.get(first['id'],self.deployment,**self.binding)['status'],'succeeded')

    def test_interrupted_claim_needs_explicit_new_cleanup_and_never_requeues_upgrade(self):
        first=self.submit();actual=self.driver.execute.side_effect
        self.driver.execute.side_effect=OSError('synthetic stopped before cleanup')
        self.assertEqual(self.requests.run_next()['status'],'needs_recovery')
        self.assertIsNone(self.requests.run_next());self.assertEqual(self.effects,0)
        self.driver.execute.side_effect=actual
        second=self.submit();self.assertNotEqual(first['id'],second['id'])
        self.assertEqual(self.requests.run_next()['status'],'succeeded')
        self.assertEqual(self.q._record(self.original)['status'],'succeeded')
        with self.q.store._write() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM application_upgrade_request').fetchone()[0],1)

    def test_read_and_expired_pending_do_not_execute_or_turn_expiry_into_worker_death(self):
        first=self.submit();record=self.requests.get(first['id'],self.deployment,**self.binding)
        with patch('tools.service_deployer.published_upgrade_cleanup.time.time',return_value=first['expires_at']+1):
            status=self.requests.status(self.original,self.deployment,**self.binding)
            self.assertFalse(status['pending']);self.assertEqual(status['latest']['status'],'queued')
            self.assertTrue(status['admission_expired'])
            self.assertEqual(self.requests.get(first['id'],self.deployment,**self.binding),record)
        self.assertEqual(self.effects,0)

    def test_inspect_only_root_authority_cannot_admit_cleanup_or_release_budget(self):
        from tools.service_deployer.upgrade_authority import UpgradeAuthority
        self.q.authority=UpgradeAuthority(self.q.coordinator);head=self.q.versions.head(self.deployment)
        ticket=self.q.authority.issue({'deployment_id':self.deployment,'head_fingerprint':head['fingerprint'],
            'source_release':head['version']['release_digest'],'target_release':head['version']['release_digest'],
            'original_id':self.original,'actions':['inspect']})
        bound=self.q.authority.redeem(ticket['token'],client_uid=1000,actor_hint='c'*64,session_hint='d'*64)
        self.binding={k:bound[k] for k in ('actor_digest','session_digest')}
        status=self.requests.status(self.original,self.deployment,**self.binding)
        self.assertFalse(status['supported']);self.assertEqual(status['reason'],'authorization_required')
        with self.assertRaises(PermissionError):
            self.requests.submit(str(uuid.uuid4()),self.original,self.deployment,expected_epoch=head['version']['root_epoch'],
                confirmation='FINISH PUBLISHED UPGRADE',**self.binding)
        self.assertEqual(self.f.f.ledger.summary()['active_operations'],1)

    def test_successful_readback_requires_authentic_original_capacity_completion(self):
        first=self.submit();self.requests.run_next()
        with self.q.store._write() as db:
            db.execute('UPDATE application_upgrade_request SET capacity_authentication=? WHERE id=?',['0'*64,self.original])
        with self.assertRaises(ValueError):self.requests.get(first['id'],self.deployment,**self.binding)

    def test_revoked_queued_request_is_rejected_without_effect_or_busy_loop(self):
        first=self.submit();self.q.authorize.side_effect=PermissionError('synthetic revoked')
        result=self.requests.run_next()
        self.assertEqual(result['id'],first['id']);self.assertEqual(result['status'],'rejected')
        self.assertEqual(self.effects,0);self.assertIsNone(self.requests.run_next())
        self.assertEqual(self.f.f.ledger.summary()['active_operations'],1)

    def test_parallel_same_key_submissions_read_back_the_same_request(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        key=str(uuid.uuid4());barrier=threading.Barrier(2)
        original=self.requests.by_key
        def simultaneous(*args,**kwargs):
            value=original(*args,**kwargs)
            if value is None:barrier.wait(timeout=10)
            return value
        with patch.object(self.requests,'by_key',side_effect=simultaneous):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results=list(pool.map(lambda _:self.submit(key),range(2)))
        self.assertEqual(results[0]['id'],results[1]['id']);self.assertEqual(self.effects,0)

    def test_agent_fixed_rpc_and_worker_use_same_cleanup_without_enabling_normal_upgrade(self):
        from tools.service_deployer.agent import DeploymentAgent
        from types import SimpleNamespace
        from tools.service_deployer.storage import StorageRegistry
        self.q._published_cleanup=self.requests
        self.assertIs(self.q.published_cleanup,self.requests)
        agent=DeploymentAgent(self.q.coordinator,{},upgrade_catalog=self.q.catalog)
        agent._application_upgrades=self.q
        agent.storage=StorageRegistry(self.deployment,{})
        agent._restore_activations=SimpleNamespace(adapter=None)
        args={'upgrade_id':self.original,'deployment_id':self.deployment,**self.binding}
        status=agent.dispatch('application_upgrade_cleanup_status',args)
        with self.assertRaises(ValueError):agent.dispatch('application_upgrade_cleanup_status',{**args,'command':'arbitrary'})
        key=str(uuid.uuid4())
        first=agent.dispatch('application_upgrade_cleanup_submit',{**args,'request_key':key,
            'expected_epoch':status['expected_epoch'],'confirmation':'FINISH PUBLISHED UPGRADE'})
        self.assertEqual(agent.dispatch('application_upgrade_cleanup_key',{**args,'request_key':key}),first)
        self.assertEqual(agent.run_next()['status'],'succeeded')
        self.assertFalse(agent.dispatch('catalog',{})['application_upgrade_control']['execution_ready'])

    def test_private_driver_resolves_current_resources_and_verifies_before_capacity_release(self):
        from tools.service_deployer.published_upgrade_cleanup import PublishedUpgradeCleanupDriver
        from tools.service_deployer.restored_upgrade_inspector import RestoredDeploymentInspector,RestoredResourceObservation
        from tools.service_deployer.upgrade_storage import UpgradeBackupStorage
        from tools.service_deployer.current_restored_application import CurrentDeploymentComponents
        from tools.service_deployer.application_versions import ApplicationVersion
        head=self.q.versions.head(self.deployment);version=ApplicationVersion(**head['version'])
        context=Mock(spec=CurrentDeploymentComponents);context.version=version
        inspector=Mock(spec=RestoredDeploymentInspector);inspector.coordinator=self.q.coordinator
        inspector.resumes=object();inspector.catalog=self.q.catalog
        inspector.inspect.return_value=RestoredResourceObservation(head['fingerprint'],context,None,None)
        storage=Mock(spec=UpgradeBackupStorage);storage.coordinator=self.q.coordinator
        storage.observe.return_value=self.f.f.registry
        self.requests.driver=PublishedUpgradeCleanupDriver(self.q,inspector,storage)
        self.submit()
        with patch('tools.service_deployer.published_upgrade_cleanup.current_deployment_components',return_value=context):
            done=self.requests.run_next()
        self.assertEqual(done['status'],'succeeded');inspector.inspect.assert_called_once()
        self.assertEqual(storage.observe.call_count,2)
        self.assertEqual(self.f.f.ledger.summary()['active_operations'],0)

    def test_startup_after_root_completion_recovers_receipt_without_repeating_effect(self):
        first=self.submit();normal=self.requests._receipt
        def interrupted(db,row,parent):
            if self.q._capacity_document(parent)['state']=='released':raise OSError('synthetic process cut before request receipt')
            return normal(db,row,parent)
        with patch.object(self.requests,'_receipt',side_effect=interrupted):
            with self.assertRaises(OSError):self.requests.run_next()
        self.assertEqual(self.f.f.ledger.summary()['active_operations'],0)
        self.assertEqual(self.requests.interrupt_running(),1)
        self.assertEqual(self.requests.get(first['id'],self.deployment,**self.binding)['status'],'succeeded')
        self.assertEqual(self.effects,1);self.assertIsNone(self.requests.run_next())

    def test_physical_verification_failure_keeps_budget_and_specific_safe_reason(self):
        self.submit();self.driver.execute.side_effect=ValueError('synthetic physical mismatch; private details')
        done=self.requests.run_next()
        self.assertEqual(done['status'],'needs_recovery')
        self.assertEqual(done['error_code'],'resource_verification_required')
        self.assertEqual(self.f.f.ledger.summary()['active_operations'],1)
        self.assertNotIn('private details',str(done))
