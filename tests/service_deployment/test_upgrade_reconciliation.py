"""Original-resource observations under fresh recovery; Docker/PG mocked."""
from dataclasses import replace
import importlib.util
import json
import unittest
from unittest.mock import Mock,patch
import uuid

import test_upgrade_phase_resources as fixture
from tools.service_deployer.upgrade_recovery import UpgradeRecoveryRequests
from tools.service_deployer.upgrade_storage import UpgradeBackupStorage


class UpgradeReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('tools.service_deployer.upgrade_reconciliation'),
            'Recovery must inspect original resources without manufacturing a live original worker')
        from tools.service_deployer.upgrade_reconciliation import RestoredUpgradeRecoveryInspector,OriginalUpgradeEvidence
        self.Inspector,self.Evidence=RestoredUpgradeRecoveryInspector,OriginalUpgradeEvidence
        self.p=fixture.UpgradePhaseResourcesTests('test_full_normal_phase_chain_checks_stopped_old_app_and_original_backup_native_new_app')
        self.p.setUp();self.addCleanup(self.p.doCleanups)
        self.q=self.p.q;self.cut='before_stop';self.original=[]
        resolve=self.p.resolve
        def interrupted(execution):
            self.original.append(execution);slot=resolve(execution)
            def verify(phase,**values):
                result=slot.verify(phase,**values)
                if phase==self.cut:raise OSError('synthetic controller interruption after verified phase')
                return result
            return replace(slot,verify=verify,prepare=lambda original:self.p.f.producer.prepare(original,self.p.context))
        self.p.main.resolver.side_effect=interrupted
        self.storage=Mock(spec=UpgradeBackupStorage);self.storage.coordinator=self.q.coordinator
        self.storage.inspect_retained.return_value=self.p.f.registry
        self.storage.registry.return_value=self.p.f.registry
        self.p.f.producer.storage=self.storage
        self.inspector=self.Inspector(self.q,self.p.resumes,self.p.f.producer)
        self.enterContext(patch('tools.service_deployer.upgrade_reconciliation.retained_restored_components',return_value=self.p.context))
        self.enterContext(patch('tools.service_deployer.upgrade_reconciliation.UpgradeJob',side_effect=self.p.inspected_job))
        self.enterContext(patch('tools.service_deployer.upgrade_reconciliation.LocalApplication',side_effect=self.p.application))

    def run_recovery(self):
        self.failed=self.p.run_worker();self.assertEqual(self.failed['status'],'needs_recovery')
        self.before=self.q._record(self.failed['id']);self.head=self.q.versions.head(self.p.f.original.deployment_id)
        self.calls=list(self.p.main.calls);self.capacity=self.p.f.ledger.summary()
        self.recoveries=UpgradeRecoveryRequests(self.q,inspector=self.inspector);self.q._recoveries=self.recoveries
        self.queued=self.recoveries.submit(str(uuid.uuid4()),self.failed['id'],self.p.f.original.deployment_id,
            self.failed['epoch'],actor_digest='c'*64,session_digest='d'*64,confirmation='INSPECT ORIGINAL UPGRADE')
        return self.recoveries.run_next()

    def assert_preserved(self):
        self.assertEqual(self.q._record(self.failed['id']),self.before)
        self.assertEqual(self.q.versions.head(self.p.f.original.deployment_id),self.head)
        self.assertEqual(self.p.main.calls,self.calls);self.assertEqual(self.p.f.ledger.summary(),self.capacity)
        with self.assertRaises(ValueError):self.original[0].check()

    def assert_phase(self,phase):
        self.cut=phase;done=self.run_recovery()
        self.assertEqual((done['status'],done['result']['stage']),('succeeded',phase))
        self.assertTrue(done['result']['resources_verified'])
        self.assertEqual(done['result']['next_action'],'review-continuation')
        self.assertEqual(done['result']['observation']['phase'],phase)
        self.assertEqual(done['result']['observation']['head_fingerprint'],self.head['fingerprint'])
        self.assertEqual(done['result']['original_id'],self.failed['id'])
        self.assertNotIn('synthetic-never-log',json.dumps(done));self.assert_preserved()

    def test_backup_complete_before_stop_is_physically_rechecked(self):self.assert_phase('before_stop')
    def test_stopped_old_app_is_not_required_to_be_running(self):self.assert_phase('quiescent')

    def test_lost_stop_receipt_is_observed_under_new_authority_without_rewriting_original(self):
        from tools.service_deployer.application_upgrades import UpgradeExecution
        self.cut='quiescent'
        normal=self.inspector
        def inspect_stopped(execution):
            self.p.phase='quiescent'
            return normal(execution)
        self.inspector=inspect_stopped
        with patch.object(UpgradeExecution,'stopped',side_effect=OSError('lost stop reply')):
            done=self.run_recovery()
        self.assertFalse(self.p.old_running)
        self.assertEqual(done['status'],'succeeded')
        self.assertTrue(done['result']['resources_verified'])
        self.assertEqual(done['result']['stage'],'quiescent')
        self.assert_preserved()

    def test_lost_stop_receipt_does_not_allow_still_running_old_application(self):
        from tools.service_deployer.application_upgrades import UpgradeExecution
        self.cut='quiescent'
        normal=self.inspector
        def running(execution):
            self.p.old_running=True
            return normal(execution)
        self.inspector=running
        with patch.object(UpgradeExecution,'stopped',side_effect=OSError('lost stop reply')):
            done=self.run_recovery()
        self.assertEqual(done['status'],'failed')
        self.assert_preserved()
    def test_created_original_native_job_is_not_replayed(self):self.assert_phase('before_native')
    def test_original_committed_native_receipt_is_rechecked(self):self.assert_phase('after_native')
    def test_created_original_new_app_is_not_started(self):self.assert_phase('before_start')
    def test_running_new_app_health_is_checked_without_publishing(self):self.assert_phase('after_start')

    def test_missing_native_root_receipt_stays_unknown_even_if_job_exited(self):
        from tools.service_deployer.application_upgrades import UpgradeExecution
        self.cut='after_native'
        with patch.object(UpgradeExecution,'native_result',side_effect=OSError('native reply lost')):done=self.run_recovery()
        self.assertTrue(self.p.native_finished)
        self.assertEqual((done['status'],done['result']['resources_verified']),('succeeded',False))
        self.assertEqual(done['result']['reason'],'original_receipt_required');self.assert_preserved()

    def test_failed_closed_original_native_job_is_inspected_without_assuming_no_commit(self):
        from tools.service_deployer.application_upgrades import UpgradeExecution
        original=self.p.inspected_job;terminal=[]
        def failed(service,transition):
            job=original(service,transition)
            job.inspected.side_effect=ValueError('original exited137; commit is unknown')
            job.inspected_terminal.return_value={'Id':'7'*64,'State':{
                'Status':'exited','Running':False,'ExitCode':137,'OOMKilled':True}}
            terminal.append(job);return job
        self.cut='after_native'
        with patch.object(UpgradeExecution,'native_result',side_effect=OSError('native reply lost')),patch(
                'tools.service_deployer.upgrade_reconciliation.UpgradeJob',side_effect=failed):
            done=self.run_recovery()
        self.assertEqual(done['status'],'succeeded')
        self.assertFalse(done['result']['resources_verified'])
        self.assertEqual(done['result']['reason'],'original_receipt_required')
        terminal[0].inspected_terminal.assert_called_once();terminal[0]._run.assert_not_called()
        self.assert_preserved()

    def test_created_new_app_without_registered_cid_is_preserved_for_discovery(self):
        from tools.service_deployer.application_upgrades import UpgradeExecution
        original=UpgradeExecution.observe
        def lost(execution,step,identity):
            if step=='new_application':raise OSError('create reply lost before Root CID')
            return original(execution,step,identity)
        self.cut='before_start'
        with patch.object(UpgradeExecution,'observe',lost),patch(
                'tools.service_deployer.compensation_application_discovery.find_application',return_value=None):
            done=self.run_recovery()
        self.assertTrue(self.p.new_created);self.assertFalse(self.p.new_running)
        self.assertEqual((done['status'],done['result']['resources_verified']),('succeeded',False))
        self.assertEqual(done['result']['reason'],'original_resources_unknown');self.assert_preserved()

    def test_missing_new_application_cid_is_discovered_readonly_without_replacing_old_null(self):
        from tools.service_deployer.application_upgrades import UpgradeExecution
        original=UpgradeExecution.observe
        def lost(execution,step,identity):
            if step=='new_application':raise OSError('creation succeeded, reply lost')
            return original(execution,step,identity)
        self.cut='before_start'
        normal=self.inspector
        def inspect_created(execution):
            self.p.phase='before_start'
            return normal(execution)
        self.inspector=inspect_created
        with patch.object(UpgradeExecution,'observe',lost),patch(
                'tools.service_deployer.compensation_application_discovery.find_application',return_value='8'*64) as discover:
            done=self.run_recovery()
        discover.assert_called_once()
        self.assertEqual(done['status'],'succeeded')
        self.assertTrue(done['result']['resources_verified'])
        self.assertEqual(done['result']['stage'],'before_start')
        self.assertEqual(done['result']['observation']['application_id'],'8'*64)
        self.assert_preserved()

    def test_discovery_name_is_only_a_candidate_and_wrong_cid_cannot_be_verified(self):
        from tools.service_deployer.application_upgrades import UpgradeExecution
        original=UpgradeExecution.observe
        def lost(execution,step,identity):
            if step=='new_application':raise OSError('creation succeeded, reply lost')
            return original(execution,step,identity)
        self.cut='before_start'
        with patch.object(UpgradeExecution,'observe',lost),patch(
                'tools.service_deployer.compensation_application_discovery.find_application',return_value='f'*64):
            done=self.run_recovery()
        self.assertEqual(done['status'],'failed')
        self.assert_preserved()

    def test_unknown_stopped_container_blocks_verified_recovery_phase(self):
        self.cut='before_start'
        normal=self.inspector
        def unknown(execution):
            self.p.unknown_at=self.cut;return normal(execution)
        self.inspector=unknown
        done=self.run_recovery();self.assertEqual((done['status'],done['result']),('failed',None));self.assert_preserved()

    def test_readonly_evidence_has_original_identity_and_no_mutating_methods(self):
        normal=self.inspector
        def check(execution):
            evidence=self.Evidence(execution)
            self.assertEqual(evidence.row['id'],self.failed['id'])
            self.assertNotEqual(execution.row['id'],evidence.row['id'])
            self.assertIsNone(evidence.row['token_hash'])
            for name in ('intent','observe','begin','publish','native_result','stopped','backed_up'):
                self.assertFalse(hasattr(evidence,name))
            with self.assertRaises(TypeError):evidence.row['id']=execution.row['id']
            return normal(execution)
        self.inspector=check;done=self.run_recovery()
        self.assertEqual(done['status'],'succeeded');self.assert_preserved()

    def test_existing_agent_worker_dispatches_private_recovery_without_enabling_upgrades(self):
        from tools.service_deployer.agent import DeploymentAgent
        self.failed=self.p.run_worker();self.assertEqual(self.failed['status'],'needs_recovery')
        self.before=self.q._record(self.failed['id']);self.head=self.q.versions.head(self.p.f.original.deployment_id)
        self.calls=list(self.p.main.calls);self.capacity=self.p.f.ledger.summary()
        recovery=UpgradeRecoveryRequests(self.q,inspector=self.inspector);self.q._recoveries=recovery
        queued=recovery.submit(str(uuid.uuid4()),self.failed['id'],self.p.f.original.deployment_id,
            self.failed['epoch'],actor_digest='c'*64,session_digest='d'*64,confirmation='INSPECT ORIGINAL UPGRADE')
        agent=DeploymentAgent(self.q.coordinator,{},upgrade_catalog=self.q.catalog);agent._application_upgrades=self.q
        done=agent.run_next()
        self.assertIsNotNone(done);self.assertEqual(done['id'],queued['id'])
        self.assertEqual(done['status'],'succeeded');self.assert_preserved()

    def test_observation_from_another_head_cannot_be_saved_as_verified(self):
        normal=self.inspector
        def other(execution):
            decision=normal(execution)
            return replace(decision,observation=replace(decision.observation,head_fingerprint='f'*64))
        self.inspector=other;done=self.run_recovery()
        self.assertEqual((done['status'],done['result']),('failed',None));self.assert_preserved()

    def test_observation_with_wrong_native_epoch_cannot_be_saved_as_verified(self):
        normal=self.inspector
        def other(execution):
            decision=normal(execution)
            return replace(decision,observation=replace(decision.observation,native_epoch=999))
        self.inspector=other;done=self.run_recovery()
        self.assertEqual((done['status'],done['result']),('failed',None));self.assert_preserved()

    def test_phase_result_cannot_substitute_the_observed_application_id(self):
        self.cut='before_start'
        normal=self.inspector
        def changed(execution):
            decision=normal(execution)
            return replace(decision,observation=replace(decision.observation,application_id='f'*64))
        self.inspector=changed
        done=self.run_recovery()
        self.assertEqual((done['status'],done['result']),('failed',None))
        self.assert_preserved()
