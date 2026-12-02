"""Separate readonly reverse receipt queries; real Root/ledger, mocked IO."""
import hashlib,importlib.util,json,unittest
from types import SimpleNamespace
from unittest.mock import Mock,patch

import test_upgrade_backup as backup_fixture
import test_upgrade_catalog as catalog_fixture
import test_upgrade_compensation_native as native_fixture
from tools.service_deployer.release import NATIVE_STATE_INSPECTION_CAPABILITY
from tools.service_deployer.upgrade_job import UpgradeJob
from tools.service_deployer.state import InstallConflict


class CompensationQueryTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('tools.service_deployer.upgrade_compensation_query'))
        from tools.service_deployer.upgrade_compensation_query import CompensationNativeInspection
        capabilities=(*backup_fixture.LEGACY_UPGRADE_CAPABILITIES,NATIVE_STATE_INSPECTION_CAPABILITY)
        self.enterContext(patch.object(backup_fixture,'LEGACY_UPGRADE_CAPABILITIES',capabilities))
        self.enterContext(patch.object(catalog_fixture,'LEGACY_UPGRADE_CAPABILITIES',capabilities))
        self.n=native_fixture.CompensationNativeTests();self.n.setUp();self.addCleanup(self.n.doCleanups)
        self.f=self.n.f;self.q=self.n.q;self.states={};self.names={};self.query_starts=0;self.query_creates=0;self.cut=None;self.bad=False
        self.enterContext(patch('tools.service_deployer.upgrade_compensation_query.UpgradeJob',side_effect=self.job))
        self.enterContext(patch('tools.service_deployer.upgrade_compensation_query._application_snapshot',
            return_value={'initialization_fingerprint':'d'*64}))
        self.outcome_check=self.enterContext(patch('tools.service_deployer.upgrade_compensation_query.verify_transition_application_state',
            create=True,return_value=SimpleNamespace(epoch=3)))
        self.enterContext(patch('tools.service_deployer.upgrade_compensation_query.discover_candidate',
            side_effect=lambda name:(self.states[self.names[name]]['Id'] if self.names.get(name) in self.states else None)))
        import tools.service_deployer.upgrade_resources as resources
        self.enterContext(patch.object(resources,'verify_pending_transition_application_state',create=True,
            side_effect=lambda *a,**kw:SimpleNamespace(epoch=3 if self.n.applied else 2,initialization_fingerprint='d'*64)))
        inventory=resources.DeploymentContainerInventory
        def observe(*args,**values):
            ids={v['Id'] for v in self.states.values()}
            base=inventory(*args,**{**values,'expected_ids':values['expected_ids']-ids}).observe()
            rows=[*base.containers,*[SimpleNamespace(container_id=v['Id'],status=v['State']['Status'],
                running=v['State']['Running']) for v in self.states.values()]]
            return SimpleNamespace(observe=lambda:SimpleNamespace(containers=tuple(rows)))
        self.enterContext(patch.object(resources,'DeploymentContainerInventory',side_effect=observe))
        self.engine=CompensationNativeInspection(self.n.driver)

    def job(self,service,transition,*,inspect=False,inspection_id=None,inspect_state=False):
        self.assertTrue(inspect)
        job=UpgradeJob(service,transition,inspect=inspect,inspection_id=inspection_id,inspect_state=inspect_state)
        self.names[job.name]=inspection_id
        job._inspect=Mock(side_effect=lambda name:self.states.get(inspection_id))
        def actual(**kwargs):
            if inspection_id not in self.states:raise ValueError('query absent')
            return self.states[inspection_id]
        job.inspected=Mock(side_effect=actual);job.inspected_terminal=Mock(side_effect=actual)
        def run(environment,*,on_created):
            self.query_creates+=1;identity=hashlib.sha256(('query:'+inspection_id).encode()).hexdigest()
            self.states[inspection_id]={'Id':identity,'RestartCount':0,'State':{'Status':'created','Running':False,
                'Pid':0,'StartedAt':'0001-01-01T00:00:00Z'}}
            on_created(identity)
            if self.cut=='created':raise OSError('synthetic query cut before start')
            self.query_starts+=1;self.states[inspection_id]['State'].update(Status='exited',Running=False)
            if self.cut=='reply':raise OSError('synthetic readonly query reply lost')
            value=self.n.receipt(transition)['transition'];value['replayed']=True
            if inspect_state:
                value={'status':'observed','action':'inspect-state','observation':{'schema_version':1,
                    'request_id':transition.request_id,'installation_id':transition.installation_id,
                    'instance_id':transition.instance_id,'fingerprint':hashlib.sha256(transition.document()).hexdigest(),
                    'schema_hash':transition.schema_hash,'initialization_fingerprint':'e'*64 if self.bad else 'd'*64,
                    'outcome':'committed' if self.n.applied else 'not_committed',
                    'release_digest':transition.to_release if self.n.applied else transition.from_release,
                    'epoch':transition.to_epoch if self.n.applied else transition.from_epoch,
                    'transition':value if self.n.applied else None}}
            else:value={'status':'completed','action':'inspect','transition':value}
            return job.receipt(value)
        job.run=Mock(side_effect=run);return job

    def failed_reverse(self,permit):
        self.n.cut='committed_reply';old=self.f.claim(permit)
        with self.assertRaises(OSError):self.n.driver.apply(old)
        new=self.n.regrant(old,permit);self.n.cut=None
        self.assertIsNone(new.step('database')['result'])
        return new

    def preserved(self):
        self.n.original_preserved();self.assertEqual((self.n.creates,self.n.starts),(1,1))

    def test_committed_reverse_receipt_is_recovered_without_rewriting_missing_stdout_or_reapplying(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.failed_reverse(permit);proof=self.engine.run(e)
            self.assertEqual(proof.outcome,'committed');self.assertEqual(proof.original_container_id,'b'*64)
            self.assertEqual(self.outcome_check.call_args.kwargs['side'],'after')
            self.assertIs(self.outcome_check.call_args.kwargs['quiescent'],True)
            self.assertEqual(self.engine.run(e),proof)
            self.assertIsNone(e.step('database')['result'])
            scene=self.n.driver.apply(e);self.assertEqual(scene.observation.native_epoch,3)
            self.assertEqual(self.query_starts,1)
        self.assertEqual(self.f.p.f.ledger.summary()['active_operations'],2);self.preserved()

    def test_not_committed_observation_is_not_success_and_does_not_restart_exited_apply(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.failed_reverse(permit);self.n.applied=False
            proof=self.engine.run(e);self.assertEqual(proof.outcome,'not_committed')
            self.assertIsNone(proof.transition_receipt)
            with self.assertRaises(ValueError):self.n.driver.apply(e)
        self.preserved()

    def test_lost_query_reply_needs_fresh_query_and_explicit_inactive_disposition(self):
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.failed_reverse(permit);self.cut='reply'
            with self.assertRaises(OSError):self.engine.run(old)
            with self.assertRaises(ValueError):self.engine.run(old)
            new=self.n.regrant(old,permit)
            with self.assertRaises(ValueError):self.engine.run(new)
            self.engine.retire(new,old.row['id'],confirmation='RETIRE READONLY COMPENSATION QUERY')
            self.cut=None;self.assertEqual(self.engine.run(new).outcome,'committed')
            self.assertEqual((self.query_creates,self.query_starts),(2,2))
        self.assertEqual(self.f.p.f.ledger.summary()['active_operations'],2);self.preserved()

    def test_query_created_cid_loss_is_preserved_and_discovered_in_a_separate_disposition(self):
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.failed_reverse(permit)
            with patch.object(self.engine.records,'observe',side_effect=OSError('synthetic query CID lost')):
                with self.assertRaises(OSError):self.engine.run(old)
            self.assertIsNone(self.engine.records.record(old,old.row['id'])['container_id'])
            new=self.n.regrant(old,permit)
            audit=self.engine.retire(new,old.row['id'],confirmation='RETIRE READONLY COMPENSATION QUERY')
            self.assertEqual(audit['observed_container_id'],self.states[old.row['id']]['Id'])
            self.assertEqual(self.engine.retire(new,old.row['id'],confirmation='RETIRE READONLY COMPENSATION QUERY'),audit)
            self.assertIsNone(self.engine.records.record(new,old.row['id'])['container_id'])
            self.assertEqual(self.engine.run(new).outcome,'committed')
            self.assertEqual((self.query_creates,self.query_starts),(2,1))
        self.preserved()

    def test_running_old_query_cannot_be_retired_or_ignored(self):
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.failed_reverse(permit);self.cut='created'
            with self.assertRaises(OSError):self.engine.run(old)
            self.states[old.row['id']]['State'].update(Status='running',Running=True)
            new=self.n.regrant(old,permit)
            with self.assertRaises(ValueError):self.engine.retire(new,old.row['id'],confirmation='RETIRE READONLY COMPENSATION QUERY')
            with self.assertRaises(ValueError):self.engine.run(new)
            self.assertEqual(self.query_creates,1)
        self.preserved()

    def test_missing_query_capacity_receipt_blocks_adoption_of_a_completed_proof(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.failed_reverse(permit);self.engine.run(e)
            with self.f.p.f.ledger._write() as db:db.execute('DELETE FROM capacity_claim WHERE operation_id=?',[e.row['id']])
            with self.assertRaises(ValueError):self.n.driver.apply(e)
        self.preserved()

    def test_wrong_initialization_fingerprint_is_not_saved_as_a_completed_query(self):
        self.bad=True
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.failed_reverse(permit)
            with self.assertRaises(ValueError):self.engine.run(e)
            self.assertIsNone(self.engine.records.record(e,e.row['id'])['result_doc'])
        self.preserved()

    def test_known_reverse_result_does_not_create_an_unnecessary_query(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.f.claim(permit);self.n.driver.apply(e)
            with self.assertRaises(ValueError):self.engine.run(e)
            self.assertEqual(self.query_creates,0);self.assertEqual(self.engine.records.rows(e),())
        self.preserved()

    def test_foreign_discovery_candidate_is_not_adopted_or_given_a_retirement_receipt(self):
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.failed_reverse(permit)
            with patch.object(self.engine.records,'observe',side_effect=OSError('synthetic query CID lost')):
                with self.assertRaises(OSError):self.engine.run(old)
            new=self.n.regrant(old,permit)
            with patch('tools.service_deployer.upgrade_compensation_query.discover_candidate',return_value='f'*64):
                with self.assertRaises(ValueError):self.engine.retire(new,old.row['id'],confirmation='RETIRE READONLY COMPENSATION QUERY')
            row=self.engine.records.record(new,old.row['id'])
            self.assertIsNone(row['container_id']);self.assertIsNone(row['retirement_doc'])
        self.preserved()

    def test_completion_reply_loss_is_closed_by_new_grant_without_running_another_query(self):
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.failed_reverse(permit);audit=self.engine.records.audit
            def lost(execution,row,kind,extra):
                if kind=='completion':raise OSError('synthetic query completion reply lost')
                return audit(execution,row,kind,extra)
            with patch.object(self.engine.records,'audit',side_effect=lost):
                with self.assertRaises(OSError):self.engine.run(old)
            row=self.engine.records.record(old,old.row['id'])
            self.assertIsNotNone(row['result_doc']);self.assertIsNone(row['completion_doc'])
            new=self.n.regrant(old,permit)
            self.engine.retire(new,old.row['id'],confirmation='RETIRE READONLY COMPENSATION QUERY')
            self.assertEqual(self.n.driver.apply(new).observation.native_epoch,3)
            self.assertEqual((self.query_starts,self.query_creates),(1,1))
        self.assertEqual(self.f.p.f.ledger.summary()['active_operations'],2);self.preserved()

    def test_query_capacity_refusal_has_a_no_child_disposition_before_next_query(self):
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.failed_reverse(permit);ledger=self.f.p.f.ledger;reserve=ledger.reserve
            def full(registry,identity,*args,**kwargs):
                if identity==old.row['id']:raise ValueError('synthetic query space unavailable')
                return reserve(registry,identity,*args,**kwargs)
            with patch.object(ledger,'reserve',side_effect=full):
                with self.assertRaises(ValueError):self.engine.run(old)
            self.assertEqual((self.query_starts,self.query_creates),(0,0))
            new=self.n.regrant(old,permit)
            audit=self.engine.retire(new,old.row['id'],confirmation='RETIRE READONLY COMPENSATION QUERY')
            self.assertEqual((audit['kind'],audit['observed_container_id']),('not_started_no_child',None))
            self.assertEqual(self.engine.run(new).outcome,'committed')
        self.preserved()

    def test_retirement_audit_cannot_substitute_a_different_known_query_cid(self):
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.failed_reverse(permit);self.cut='reply'
            with self.assertRaises(OSError):self.engine.run(old)
            new=self.n.regrant(old,permit)
            self.engine.retire(new,old.row['id'],confirmation='RETIRE READONLY COMPENSATION QUERY')
            row=self.engine.records.record(new,old.row['id']);audit=json.loads(row['retirement_doc'])
            audit['observed_container_id']='f'*64
            from tools.service_deployer.backup_requests import _encoded
            doc=_encoded(audit).decode()
            with self.q.store._write() as db:db.execute(
                'UPDATE upgrade_compensation_native_query SET retirement_doc=?,retirement_auth=? WHERE id=?',
                [doc,self.engine.records._mac(b'retirement',{'document':doc}),old.row['id']])
            with self.assertRaises(ValueError):self.engine.records.record(new,old.row['id'])
        self.preserved()

    def test_finished_query_closes_its_own_peak_when_parent_future_space_is_unavailable(self):
        from tools.service_deployer.capacity import CapacityError
        ledger=self.f.p.f.ledger;space=ledger._space
        def future(db,row,registry):
            if self.query_starts:raise CapacityError('synthetic future-work capacity unavailable after query completed')
            return space(db,row,registry)
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.failed_reverse(permit)
            with patch.object(ledger,'_space',side_effect=future):
                with self.assertRaises(CapacityError):self.engine.run(e)
            row=self.engine.records.record(e,e.row['id'])
            self.assertIsNotNone(row['result_doc']);self.assertIsNotNone(row['completion_doc'])
            self.assertTrue(ledger.completed(e.row['id'],self.f.deployment,epoch=e.row['root_epoch']))
        self.assertEqual(ledger.summary()['active_operations'],2);self.preserved()
