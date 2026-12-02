"""Compensation stop boundary with real Root journals and mocked Docker IO."""
import importlib.util,unittest,uuid
from unittest.mock import patch

import test_upgrade_compensation_scene as scene_fixture
from tools.service_deployer.capacity import CapacityError
from tools.service_deployer.state import InstallConflict


class CompensationStopTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('tools.service_deployer.upgrade_compensation'))
        from tools.service_deployer.upgrade_compensation import CompensationDriver
        self.f=scene_fixture.CompensationSceneTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.q=self.f.q;self.stops=0;self.lost=False;self.revoke=False;self.unknown=False;self.late_foreign=False
        self.driver=CompensationDriver(self.f.inspector())
        def app(service):
            value=self.f.p.application(service)
            value.inspect.side_effect=lambda *a,**kw:{'Id':'8'*64,'State':{
                'Status':self.f.target_state,'Running':self.f.target_state=='running'}}
            def stop(environment,identity,*,check_current,before_stop):
                self.assertEqual(identity,'8'*64);check_current()
                if self.late_foreign:self.f.foreign=True
                before_stop(identity)
                if self.revoke:
                    with patch.object(self.q,'authorize',side_effect=PermissionError('synthetic revoked grant')):check_current()
                check_current();self.stops+=1
                if self.unknown:raise OSError('synthetic stop outcome unknown')
                self.f.target_state='exited'
                if self.lost:raise OSError('synthetic stop reply lost')
                return {'container_id':identity,'stopped':True}
            value.stop_existing.side_effect=stop
            return value
        self.enterContext(patch('tools.service_deployer.upgrade_compensation.LocalApplication',side_effect=app))

    def stop(self,execution):return self.driver.stop_original_target(execution)

    def test_running_unhealthy_target_is_stopped_once_with_durable_exact_cid(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.f.claim(permit);result=self.stop(e)
            self.assertEqual((result.observation.target_id,result.observation.target_state),('8'*64,'exited'))
            self.assertEqual(e.step('stop_target')['container_id'],'8'*64)
            self.assertEqual(e.step('stop_target')['result'],{'container_id':'8'*64,'quiescent':True,'state':'exited'})
            self.stop(e);self.assertEqual(self.stops,1)
        self.f.unchanged()

    def test_lost_stop_reply_is_reconciled_under_fresh_grant_without_second_stop(self):
        self.lost=True
        with self.q.coordinator.exclusive_operation() as permit:
            first=self.f.claim(permit)
            with self.assertRaises(OSError):self.stop(first)
            self.assertIsNone(first.step('stop_target')['result'])
            operation=first.row['operation_id'];first.interrupt()
            with self.assertRaises(InstallConflict):first.check()
            grant=self.f.ops.authorize(str(uuid.uuid4()),operation,
                self.f.ops.maintenance_epoch(operation,actor_digest='e'*64,session_digest='f'*64),
                actor_digest='e'*64,session_digest='f'*64,confirmation='AUTHORIZE ORIGINAL COMPENSATION')
            second=self.f.ops.claim(grant['id'],permit=permit)
            self.stop(second);self.assertEqual(self.stops,1)
            self.assertEqual(second.step('stop_target')['result']['state'],'exited')
        self.f.unchanged()

    def test_already_exited_target_is_retained_without_stop(self):
        self.f.target_state='exited'
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.f.claim(permit);self.stop(e)
            self.assertEqual(e.step('stop_target')['result']['state'],'exited')
        self.assertEqual(self.stops,0);self.f.unchanged()

    def test_never_started_target_is_preserved_without_stop_or_start(self):
        self.f.target_state='created'
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.f.claim(permit);self.stop(e)
            self.assertEqual(e.step('stop_target')['result']['state'],'created')
        self.assertEqual(self.stops,0);self.f.unchanged()

    def test_target_running_again_after_recorded_quiescence_is_not_stopped_again(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.f.claim(permit);self.stop(e);self.f.target_state='running'
            with self.assertRaises(ValueError):self.stop(e)
        self.assertEqual(self.stops,1);self.f.unchanged()

    def test_revoked_authority_after_intent_does_not_stop_target(self):
        self.revoke=True
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.f.claim(permit)
            with self.assertRaises(PermissionError):self.stop(e)
            self.assertIsNotNone(e.step('stop_target'));self.assertIsNone(e.step('stop_target')['result'])
        self.assertEqual(self.stops,0);self.f.unchanged()

    def test_missing_original_peak_blocks_before_stop_intent(self):
        with self.f.p.f.ledger._write() as db:
            db.execute('DELETE FROM capacity_claim WHERE operation_id=?',[self.f.failed['id']])
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.f.claim(permit)
            with self.assertRaises(CapacityError):self.stop(e)
            self.assertIsNone(e.step('stop_target'))
        self.assertEqual(self.stops,0)

    def test_insufficient_space_blocks_before_stop_intent_without_releasing_peak(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.f.claim(permit)
            with patch.object(self.f.p.f.ledger,'_space',side_effect=CapacityError('synthetic low space')):
                with self.assertRaises(CapacityError):self.stop(e)
            self.assertIsNone(e.step('stop_target'))
        self.assertEqual(self.stops,0);self.f.unchanged()

    def test_intent_saved_before_cid_reply_loss_can_rebind_the_already_known_original_cid(self):
        with self.q.coordinator.exclusive_operation() as permit:
            first=self.f.claim(permit)
            with patch.object(first,'observe',side_effect=OSError('synthetic control reply lost before stop')):
                with self.assertRaises(OSError):self.stop(first)
            self.assertEqual(self.stops,0);self.assertIsNone(first.step('stop_target')['container_id'])
            operation=first.row['operation_id'];first.interrupt()
            grant=self.f.ops.authorize(str(uuid.uuid4()),operation,
                self.f.ops.maintenance_epoch(operation,actor_digest='e'*64,session_digest='f'*64),
                actor_digest='e'*64,session_digest='f'*64,confirmation='AUTHORIZE ORIGINAL COMPENSATION')
            second=self.f.ops.claim(grant['id'],permit=permit)
            self.stop(second);self.assertEqual(self.stops,1)
            self.assertEqual(second.step('stop_target')['container_id'],'8'*64)
        self.f.unchanged()

    def test_peak_advanced_to_release_phase_cannot_authorize_a_compensation_stop(self):
        with self.f.p.f.ledger._write() as db:
            db.execute('UPDATE capacity_claim SET cursor=1 WHERE operation_id=?',[self.f.failed['id']])
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.f.claim(permit)
            with self.assertRaises(CapacityError):self.stop(e)
            self.assertIsNone(e.step('stop_target'))
        self.assertEqual(self.stops,0)

    def test_foreign_peak_worker_is_not_adopted_for_compensation(self):
        with self.f.p.f.ledger._write() as db:
            db.execute("UPDATE capacity_claim SET epoch=epoch+1,token_hash=? WHERE operation_id=?",['f'*64,self.f.failed['id']])
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.f.claim(permit)
            with self.assertRaises(CapacityError):self.stop(e)
            self.assertIsNone(e.step('stop_target'))
        self.assertEqual(self.stops,0)

    def test_pending_stop_with_still_running_target_is_not_automatically_replayed(self):
        self.unknown=True
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.f.claim(permit)
            with self.assertRaises(OSError):self.stop(e)
            self.assertEqual(self.stops,1);self.assertIsNone(e.step('stop_target')['result'])
            with self.assertRaises(InstallConflict):self.stop(e)
            self.assertEqual(self.stops,1)
        self.f.unchanged()

    def test_resource_change_at_stop_boundary_is_rejected_before_intent(self):
        self.late_foreign=True
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.f.claim(permit)
            with self.assertRaises(ValueError):self.stop(e)
            self.assertIsNone(e.step('stop_target'))
        self.assertEqual(self.stops,0);self.f.unchanged()
