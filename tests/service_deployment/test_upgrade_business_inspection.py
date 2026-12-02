"""Own original-business receipt probe; Root/ledger real, Docker/PG mocked."""
import hashlib
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch
import uuid

import test_upgrade_phase_resources as fixture
import test_upgrade_business_steps as business_fixture_module
from tools.service_deployer.business_maintenance_job import BusinessMaintenanceJob
from tools.service_deployer.secrets_store import DeploymentSecrets
from tools.service_deployer.upgrade_recovery import UpgradeRecoveryRequests,UpgradeRecoveryDecision


class UpgradeBusinessInspectionTests(unittest.TestCase):
    def setUp(self):
        from tools.service_deployer.upgrade_business_inspection import UpgradeBusinessInspection
        self.p=fixture.UpgradePhaseResourcesTests('test_full_normal_phase_chain_checks_stopped_old_app_and_original_backup_native_new_app')
        self.p.setUp();self.addCleanup(self.p.doCleanups)
        self.scene_action=getattr(self,'scene_action','pause' if self._testMethodName==
            'test_missing_pause_receipt_uses_closed_observation_plus_quiescence_without_forged_result' else 'close')
        business_fixture_module.business_fixture(self.p.main.f);self.q=self.p.q;self.context=self.p.context;self.registry=self.p.f.registry
        helper=object.__new__(business_fixture_module.UpgradeBusinessStepsTests);helper.q=self.q;self.helper=helper
        self.original=self.p.main.f.submit()
        def lost(e):
            e.begin();self.p.f.producer.prepare(e,self.context,self.registry)
            driver=self.q.catalog.driver(e.approval)[0]
            saved={'runtime':{**self.context.environments['runtime'],'CONVERSATIONS_RELEASE_DIGEST':e.approval.to_release},
                'migration':{**self.context.environments['migration'],'CONVERSATIONS_RELEASE_DIGEST':driver.digest}}
            DeploymentSecrets(self.q.store,self.q.coordinator.key).get_or_create('application-upgrade-env:'+e.row['id'],lambda:saved)
            self.transition=e.transition;self.value=helper.value(e,'close',replayed=True)
            e.intent('business_close',helper.contract(e,'close'));e.observe('business_close','4'*64)
            if self.scene_action=='pause':
                e.business_result('close',helper.value(e,'close'))
                e.intent('old_application',{'container_id':e.original.container_id,'image_id':e.original.image_id})
                e.stopped({'container_id':e.original.container_id,'stopped':True});self.p.old_running=False
                e.intent('business_pause',helper.contract(e,'pause'));e.observe('business_pause','5'*64)
            raise OSError('original closed but Root receipt lost')
        self.q.backend=SimpleNamespace(execute=lost)
        self.assertEqual(self.q.run_next()['status'],'needs_recovery')
        self.before=self.q._record(self.original['id']);self.ledger=self.p.f.ledger
        self.engine=UpgradeBusinessInspection(self.q,control_bytes=8*1024**2)
        self.enterContext(patch.object(self.engine,'_require_root'))
        root=self.q.store.root/'owned-docker-root';root.mkdir(mode=0o700)
        self.enterContext(patch('tools.service_deployer.upgrade_business_inspection.runtime_root',return_value={
            'path':str(root),'device':root.stat().st_dev,'inode':root.stat().st_ino,'mount_id':''}))
        self.jobs=[];self.states={};self.original_running=False;self.bad_head=False;self.proofs=[];self.reported_state='closed'
        self.executions=[];self.lose_cid=False
        self.enterContext(patch('tools.service_deployer.upgrade_business_inspection.BusinessMaintenanceJob',side_effect=self.job))
        self.requests=UpgradeRecoveryRequests(self.q,inspector=self.inspect);self.q._recoveries=self.requests

    def job(self,service,transition,*,action,inspection_id=None):
        job=BusinessMaintenanceJob(service,transition,action=action,inspection_id=inspection_id)
        if action!='inspect':
            original={'Id':('4' if action=='close' else '5')*64,'State':{'Status':'running' if self.original_running else 'exited',
                'Running':self.original_running,'ExitCode':0 if self.scene_action=='pause' and action=='close' else 1}}
            job.inspected_terminal=Mock(return_value=original);job.inspected=Mock(return_value=original)
            return job
        job._inspect=Mock(side_effect=lambda name:self.states.get(inspection_id))
        job.inspected=Mock(side_effect=lambda **kw:self.states[inspection_id])
        job.inspected_terminal=Mock(side_effect=lambda:self.states[inspection_id])
        def run(environment,*,on_created):
            self.assertEqual(self.ledger.summary()['active_operations'],2)
            self.assertNotEqual(inspection_id,self.executions[-1].row['id'])
            identity=hashlib.sha256(inspection_id.encode()).hexdigest()
            self.states[inspection_id]={'Id':identity,'RestartCount':0,'State':{'Status':'created','Running':False,
                'StartedAt':'0001-01-01T00:00:00Z','ExitCode':0}}
            if self.lose_cid:raise OSError('readonly create reply lost')
            on_created(identity);self.states[inspection_id]['State'].update(Status='exited')
            value={**self.value,'state':self.reported_state}
            if self.reported_state=='not_started':value.update(snapshot_hash=None,accounts=None)
            if self.bad_head:
                value['epoch']=transition.to_epoch;value['release_digest']=transition.to_release
            return {'maintenance':value}
        job.run=Mock(side_effect=run);self.jobs.append(job);return job

    def inspect(self,e):
        self.executions.append(e)
        proof=self.engine.run(e,self.context,self.registry);self.proofs.append(proof)
        self.assertEqual(self.engine.run(e,self.context,self.registry),proof)
        return UpgradeRecoveryDecision('resource_observation_required',False,'original_receipt_required')

    def submit(self):
        return self.requests.submit(str(uuid.uuid4()),self.original['id'],self.context.version.deployment_id,
            self.before['epoch'],actor_digest='c'*64,session_digest='d'*64,confirmation='INSPECT ORIGINAL UPGRADE')

    def test_own_business_probe_recovers_closed_state_without_rewriting_original_or_native(self):
        self.submit();done=self.requests.run_next();self.assertEqual(done['status'],'succeeded')
        proof=self.proofs[0]
        self.assertEqual(proof.maintenance['state'],'closed');self.assertEqual(proof.original_container_id,'4'*64)
        self.assertEqual(self.q._record(self.original['id']),self.before)
        self.assertEqual(self.ledger.summary()['active_operations'],1)
        with self.q.store._write() as db:
            self.assertIsNone(db.execute("SELECT result_doc FROM application_upgrade_step WHERE request_id=? AND step='business_close'",[self.original['id']]).fetchone()[0])

    def test_running_original_writer_is_rejected_before_creating_probe(self):
        self.original_running=True;self.submit()
        self.assertEqual(self.requests.run_next()['status'],'failed');self.assertEqual(self.jobs,[])
        self.assertEqual(self.ledger.summary()['active_operations'],1)

    def test_wrong_native_head_in_business_receipt_stays_unknown_and_retains_probe_hold(self):
        self.bad_head=True;self.submit()
        self.assertEqual(self.requests.run_next()['status'],'failed')
        self.assertEqual(self.proofs,[]);self.assertEqual(self.ledger.summary()['active_operations'],2)
        self.assertEqual(self.jobs[0].run.call_count,1)

    def test_lost_probe_cid_is_retired_under_new_authority_without_forging_old_observation(self):
        self.lose_cid=True;first=self.submit();self.assertEqual(self.requests.run_next()['status'],'failed')
        prior=self.engine._identity(self.executions[-1]);original_row=self.engine._record(prior)
        self.assertIsNone(original_row['container_id']);self.assertEqual(self.ledger.summary()['active_operations'],2)
        self.lose_cid=False
        def retire(e):
            result=self.engine.retire(e,self.context,self.registry,prior,confirmation='RETIRE READONLY INSPECTION')
            self.assertEqual(result['kind'],'inactive_readonly')
            self.assertIsNone(self.engine._record(prior)['container_id'])
            return self.inspect(e)
        self.requests.inspector=retire;second=self.submit();self.assertNotEqual(first['id'],second['id'])
        self.assertEqual(self.requests.run_next()['status'],'succeeded')
        self.assertEqual(self.ledger.summary()['active_operations'],1)
        self.assertEqual(self.q._record(self.original['id']),self.before)

    def test_business_engine_cannot_be_bound_as_native_transition_evidence(self):
        def inspect(e):
            result=self.inspect(e)
            with self.assertRaises(ValueError):e.bind_native_inspection(self.engine,self.context,self.registry)
            return result
        self.requests.inspector=inspect;self.submit()
        self.assertEqual(self.requests.run_next()['status'],'succeeded')

    def test_revocation_at_probe_capacity_completion_boundary_keeps_its_hold(self):
        complete=self.ledger.complete
        def revoke(*args,**kwargs):
            self.q.authorize.side_effect=ValueError('revoked before readonly capacity completion')
            return complete(*args,**kwargs)
        self.ledger.complete=revoke;self.submit()
        self.assertEqual(self.requests.run_next()['status'],'failed')
        self.assertEqual(self.ledger.summary()['active_operations'],2)

    def test_recorded_observation_keeps_original_step_missing_and_binds_exact_creator(self):
        from tools.service_deployer.upgrade_business_inspection import recorded_business_observation
        self.submit();self.assertEqual(self.requests.run_next()['status'],'succeeded')
        with self.q.store._write() as db:
            observation=recorded_business_observation(self.q,db,self.before,'business_close')
            self.assertEqual(observation.maintenance['state'],'closed')
            self.assertEqual(observation.creator_id,self.executions[0].row['id'])
            self.assertNotEqual(observation.inspection_id,observation.creator_id)
            self.assertIsNone(db.execute("SELECT result_doc FROM application_upgrade_step WHERE request_id=? AND step='business_close'",[self.original['id']]).fetchone()[0])
        with self.ledger._write() as db:
            db.execute("UPDATE capacity_claim SET state='active',cursor=0 WHERE operation_id=?",[observation.inspection_id])
        with self.q.store._write() as db:
            with self.assertRaises(ValueError):recorded_business_observation(self.q,db,self.before,'business_close')

    def test_recorded_observation_accepts_authenticated_retirement_after_lost_capacity_reply(self):
        from tools.service_deployer.upgrade_business_inspection import recorded_business_observation
        self.submit();complete=self.ledger.complete
        def lost(*args,**kwargs):
            complete(*args,**kwargs);raise OSError('completed capacity reply lost')
        with patch.object(self.ledger,'complete',side_effect=lost):
            self.assertEqual(self.requests.run_next()['status'],'failed')
        prior=self.engine._identity(self.executions[-1])
        self.assertIsNone(self.engine._record(prior)['completion_auth'])
        def inspect(e):
            self.engine.retire(e,self.context,self.registry,prior,confirmation='RETIRE READONLY INSPECTION')
            proof=self.engine.read(e,self.context,self.registry,prior)
            with self.q.store._write() as db:
                observed=recorded_business_observation(self.q,db,self.before,'business_close')
                self.assertIsNotNone(observed)
                self.assertEqual(observed.maintenance,proof.maintenance)
                db.execute("UPDATE application_upgrade_business_inspection_retirement SET authentication=? WHERE inspection_id=?",['0'*64,prior])
                with self.assertRaises(ValueError):recorded_business_observation(self.q,db,self.before,'business_close')
            return UpgradeRecoveryDecision('resource_observation_required',False,'original_receipt_required')
        self.requests.inspector=inspect;self.submit()
        self.assertEqual(self.requests.run_next()['status'],'succeeded')
        self.assertEqual(self.ledger.summary()['active_operations'],1)

    def phase_inspector(self):
        from tools.service_deployer.upgrade_reconciliation import RestoredUpgradeRecoveryInspector
        from tools.service_deployer.upgrade_storage import UpgradeBackupStorage
        self.p.f.producer.storage=Mock(spec=UpgradeBackupStorage)
        self.p.f.producer.storage.inspect_retained.return_value=self.registry
        self.p.f.producer.storage.coordinator=self.q.coordinator
        self.enterContext(patch('tools.service_deployer.upgrade_reconciliation.retained_restored_components',return_value=self.context))
        self.enterContext(patch('tools.service_deployer.upgrade_resources.BusinessMaintenanceJob',side_effect=self.job))
        inventory=self.p.inventory
        def counted(*args,**kwargs):
            auxiliary={'4'*64:('exited',False),'5'*64:('exited',False)}
            auxiliary.update({r['Id']:(r['State']['Status'],r['State']['Running']) for r in self.states.values()})
            ids=kwargs['expected_ids'];base=inventory(*args,**{**kwargs,'expected_ids':frozenset(set(ids)-set(auxiliary))})
            rows=list(base.observe().containers)
            rows.extend(SimpleNamespace(container_id=i,status=auxiliary[i][0],running=auxiliary[i][1]) for i in ids if i in auxiliary)
            return SimpleNamespace(observe=lambda:SimpleNamespace(containers=tuple(rows)))
        self.enterContext(patch('tools.service_deployer.upgrade_resources.DeploymentContainerInventory',side_effect=counted))
        self.p.phase='quiescent' if self.scene_action=='pause' else 'before_stop'
        inspector=RestoredUpgradeRecoveryInspector(self.q,self.p.resumes,self.p.f.producer,business_inspection=self.engine)
        def inspect(e):
            self.executions.append(e);return inspector(e)
        return inspect

    def test_full_readonly_phase_uses_recorded_close_and_counts_its_probe_without_backfill(self):
        self.requests.inspector=self.phase_inspector();self.submit();done=self.requests.run_next()
        self.assertEqual(done['status'],'succeeded')
        self.assertTrue(done['result']['resources_verified']);self.assertEqual(done['result']['stage'],'before_stop')
        self.assertEqual(done['result']['observation']['resources'],6)
        self.assertEqual(len(done['result']['observation']['inspection_ids']),1)
        self.assertEqual(self.q._record(self.original['id']),self.before)
        with self.q.store._write() as db:
            self.assertIsNone(db.execute("SELECT result_doc FROM application_upgrade_step WHERE request_id=? AND step='business_close'",[self.original['id']]).fetchone()[0])

    def test_missing_pause_receipt_uses_closed_observation_plus_quiescence_without_forged_result(self):
        other=self
        other.requests.inspector=other.phase_inspector();other.submit();done=other.requests.run_next()
        self.assertEqual(done['status'],'succeeded');self.assertTrue(done['result']['resources_verified'])
        self.assertEqual(done['result']['stage'],'quiescent');self.assertEqual(done['result']['observation']['resources'],7)
        with other.q.store._write() as db:
            self.assertIsNone(db.execute("SELECT result_doc FROM application_upgrade_step WHERE request_id=? AND step='business_pause'",[other.original['id']]).fetchone()[0])
        self.assertEqual(other.q._record(other.original['id']),other.before)

    def test_not_started_or_unknown_inventory_never_becomes_verified_business_phase(self):
        self.requests.inspector=self.phase_inspector();self.reported_state='not_started';self.submit()
        done=self.requests.run_next();self.assertEqual(done['status'],'succeeded')
        self.assertFalse(done['result']['resources_verified'])
        self.reported_state='closed';self.p.unknown_at='before_stop';self.submit()
        self.assertEqual(self.requests.run_next()['status'],'failed')
        self.assertEqual(self.q._record(self.original['id']),self.before)

    def test_empty_business_probe_inventory_still_rejects_foreign_recovery(self):
        from tools.service_deployer.upgrade_recovery import UpgradeRecoveryExecution
        foreign=Mock(spec=UpgradeRecoveryExecution);foreign.requests=SimpleNamespace(queue=object())
        foreign.check.return_value=self.before
        with self.assertRaises(ValueError):self.engine.resource_ids(foreign)

    def test_recorded_business_observation_does_not_take_host_ledger_writer(self):
        from tools.service_deployer.upgrade_business_inspection import recorded_business_observation
        self.submit();self.assertEqual(self.requests.run_next()['status'],'succeeded')
        with self.q.store._write() as db:
            with self.ledger._write():
                with patch.object(self.ledger,'_write',side_effect=AssertionError('nested host writer')):
                    observed=recorded_business_observation(self.q,db,self.before,'business_close')
        self.assertEqual(observed.maintenance['state'],'closed')
