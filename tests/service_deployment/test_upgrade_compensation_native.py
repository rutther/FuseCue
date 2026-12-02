"""Reverse native stage: real Root/ledger, mocked Docker and business PG IO."""
import hashlib,importlib.util,json,unittest,uuid
from types import SimpleNamespace
from unittest.mock import Mock,patch

import test_upgrade_compensation_stop as stop_fixture
from tools.service_deployer.execution_resources import directory_identity
from tools.service_deployer.state import InstallConflict
from tools.service_deployer.upgrade_job import UpgradeJob as RealJob


class CompensationNativeTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('tools.service_deployer.upgrade_compensation_native'))
        from tools.service_deployer.upgrade_compensation_native import CompensationNativeDriver
        self.g=stop_fixture.CompensationStopTests();self.g.setUp();self.addCleanup(self.g.doCleanups)
        self.f=self.g.f;self.q=self.f.q;self.cid=None;self.status=None;self.applied=False
        self.starts=0;self.creates=0;self.cut=None;self.jobs=[];self.bad_receipt=False;self.race=False
        self.enterContext(patch('tools.service_deployer.upgrade_compensation_native.require_root'))
        self.enterContext(patch('tools.service_deployer.upgrade_compensation_native.runtime_root',side_effect=lambda service:{
            'path':str(self.q.store.root),**directory_identity(self.q.store.root)}))
        self.enterContext(patch('tools.service_deployer.upgrade_compensation_native.UpgradeJob',side_effect=self.job))
        import tools.service_deployer.upgrade_resources as resources
        original_inventory=resources.DeploymentContainerInventory
        def inventory(*args,**values):
            requested=values['expected_ids'];values={**values,'expected_ids':requested-({'b'*64} if self.cid else set())}
            result=original_inventory(*args,**values).observe();rows=list(result.containers)
            if self.cid:rows.append(SimpleNamespace(container_id=self.cid,status=self.status,running=False))
            return SimpleNamespace(observe=lambda:SimpleNamespace(containers=tuple(rows)))
        self.enterContext(patch.object(resources,'DeploymentContainerInventory',side_effect=inventory))
        def native(*args,side,quiescent):
            transition=args[3]
            if transition.request_id==self.f.failed['id']:
                if self.applied:raise ValueError('original side no longer current after reverse commit')
                self.assertEqual(side,'after')
            else:
                self.assertTrue(quiescent);self.assertEqual(side,'after' if self.applied else 'before')
                self.assertEqual((transition.from_epoch,transition.to_epoch),(2,3))
            return SimpleNamespace(epoch=3 if self.applied else 2)
        self.f.p.native.side_effect=native
        self.driver=CompensationNativeDriver(self.g.driver)

    def receipt(self,transition):
        return {'status':'completed','action':'apply','transition':{'request_id':transition.request_id,
            'installation_id':transition.installation_id,'instance_id':transition.instance_id,
            'release_digest':transition.to_release,'epoch':transition.to_epoch,
            'fingerprint':hashlib.sha256(transition.document()).hexdigest(),'replayed':False}}

    def job(self,service,transition):
        job=RealJob(service,transition);self.jobs.append(job)
        def inspect(**kw):
            if self.cid is None:raise ValueError('reverse job absent')
            if self.status=='created' and not kw.get('allow_created',False):raise ValueError('not terminal')
            return {'Id':self.cid,'RestartCount':0,'State':{'Status':self.status,'Running':False,'Pid':0,
                'StartedAt':'0001-01-01T00:00:00Z' if self.status=='created' else '2026-11-06T00:00:00Z'}}
        job.inspected=Mock(side_effect=inspect);job.inspected_terminal=Mock(side_effect=inspect)
        job._inspect=Mock(side_effect=lambda name:None if self.cid is None else inspect(allow_created=True))
        def complete():
            self.starts+=1;self.applied=True;self.status='exited'
            if self.cut=='committed_reply':raise OSError('synthetic reverse commit reply lost')
            value=self.receipt(transition)
            if self.bad_receipt:value['transition']['request_id']=str(uuid.uuid4())
            return value
        def run(environment,*,on_created):
            self.creates+=1;self.cid='b'*64;self.status='created'
            if self.race:self.f.target_state='running'
            on_created(self.cid)
            if self.cut=='created':raise OSError('synthetic worker cut before reverse start')
            return complete()
        def start(identity,environment,*,check_current,before_start):
            self.assertEqual((identity,self.status),('b'*64,'created'));check_current();before_start(identity)
            return complete()
        job.run=Mock(side_effect=run);job.start_existing=Mock(side_effect=start)
        return job

    def regrant(self,execution,permit):
        operation=execution.row['operation_id'];execution.interrupt()
        grant=self.f.ops.authorize(str(uuid.uuid4()),operation,
            self.f.ops.maintenance_epoch(operation,actor_digest='e'*64,session_digest='f'*64),
            actor_digest='e'*64,session_digest='f'*64,confirmation='AUTHORIZE ORIGINAL COMPENSATION')
        return self.f.ops.claim(grant['id'],permit=permit)

    def original_preserved(self):
        self.assertEqual(self.q._record(self.f.failed['id']),self.f.parent)
        self.assertEqual(self.q.versions.head(self.f.deployment),self.f.head)
        self.assertEqual(self.f.p.main.calls,self.f.calls)

    def test_reverse_uses_stable_operation_and_new_epoch_with_retained_peak_and_no_publication(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.f.claim(permit);scene=self.driver.apply(e)
            self.assertEqual((scene.observation.native_epoch,scene.observation.reverse_id),(3,'b'*64))
            result=e.step('database')['result'];self.assertEqual(result,self.receipt(e.transition)['transition'])
            self.assertNotEqual(result['request_id'],self.f.failed['id'])
            self.driver.apply(e);self.assertEqual((self.starts,self.creates,self.g.stops),(1,1,1))
        self.assertEqual(self.f.p.f.ledger.summary()['active_operations'],2);self.original_preserved()

    def test_created_reverse_child_continues_exact_cid_under_new_grant_without_create(self):
        self.cut='created'
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.f.claim(permit)
            with self.assertRaises(OSError):self.driver.apply(old)
            self.assertEqual((self.starts,self.creates),(0,1));new=self.regrant(old,permit)
            self.cut=None;scene=self.driver.apply(new)
            self.assertEqual(scene.observation.native_epoch,3);self.assertEqual((self.starts,self.creates),(1,1))
            with self.assertRaises(InstallConflict):old.check()
        self.original_preserved()

    def test_committed_but_reply_lost_is_not_started_or_applied_again(self):
        self.cut='committed_reply'
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.f.claim(permit)
            with self.assertRaises(OSError):self.driver.apply(old)
            self.assertIsNone(old.step('database')['result']);new=self.regrant(old,permit)
            with self.assertRaises(ValueError):self.driver.apply(new)
            self.assertEqual((self.starts,self.creates),(1,1))
        self.assertEqual(self.f.p.f.ledger.summary()['active_operations'],2);self.original_preserved()

    def test_lost_cid_observation_keeps_unknown_created_child_without_recreate_or_name_adoption(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.f.claim(permit);observe=e.observe
            def lost(name,identity):
                if name=='database':raise OSError('synthetic control CID response lost')
                return observe(name,identity)
            with patch.object(e,'observe',side_effect=lost):
                with self.assertRaises(OSError):self.driver.apply(e)
            self.assertEqual((self.starts,self.creates),(0,1));new=self.regrant(e,permit)
            with self.assertRaises(ValueError):self.driver.apply(new)
            self.assertEqual((self.starts,self.creates),(0,1));self.assertIsNone(new.step('database')['container_id'])
        self.original_preserved()

    def test_target_restart_after_stop_blocks_reverse_start_and_retains_created_child(self):
        self.race=True
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.f.claim(permit)
            with self.assertRaises(ValueError):self.driver.apply(e)
            self.assertEqual((self.starts,self.creates),(0,1));self.assertIsNone(e.step('database')['result'])
        self.original_preserved()

    def test_wrong_transition_reply_is_never_recorded_as_committed(self):
        self.bad_receipt=True
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.f.claim(permit)
            with self.assertRaises(ValueError):self.driver.apply(e)
            self.assertIsNone(e.step('database')['result'])
        self.original_preserved()

    def test_foreign_extra_capacity_owner_cannot_be_adopted_by_new_worker(self):
        self.cut='created'
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.f.claim(permit)
            with self.assertRaises(OSError):self.driver.apply(old)
            with self.f.p.f.ledger._write() as db:
                db.execute('UPDATE capacity_claim SET token_hash=? WHERE operation_id=?',['f'*64,old.row['operation_id']])
            new=self.regrant(old,permit)
            with self.assertRaises(ValueError):self.driver.apply(new)
            self.assertEqual((self.starts,self.creates),(0,1))
        self.original_preserved()

    def test_extra_admission_failure_does_not_stop_the_original_failed_target(self):
        ledger=self.f.p.f.ledger;reserve=ledger.reserve
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.f.claim(permit)
            def full(registry,identity,*args,**kwargs):
                if identity==e.row['operation_id']:raise ValueError('synthetic extra metadata space unavailable')
                return reserve(registry,identity,*args,**kwargs)
            with patch.object(ledger,'reserve',side_effect=full):
                with self.assertRaises(ValueError):self.driver.apply(e)
            self.assertEqual((self.g.stops,self.starts,self.creates),(0,0,0))
            self.assertIsNone(e.step('stop_target'));self.assertEqual(self.f.target_state,'running')
        self.original_preserved()

    def test_changed_docker_data_root_after_admission_blocks_container_creation(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.f.claim(permit)
            import tools.service_deployer.upgrade_compensation_native as native
            original=self.g.driver.stop_original_target
            def switched(execution):
                scene=original(execution)
                native.runtime_root.side_effect=lambda service:{'path':str(self.q.store.root),'device':-1,'inode':-1,'mount_id':'changed'}
                return scene
            with patch.object(self.g.driver,'stop_original_target',side_effect=switched):
                with self.assertRaises(ValueError):self.driver.apply(e)
            self.assertEqual((self.starts,self.creates),(0,0))
        self.original_preserved()

    def test_extra_reservation_reply_loss_is_taken_over_by_fresh_grant_before_stop(self):
        ledger=self.f.p.f.ledger;reserve=ledger.reserve
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.f.claim(permit);operation=old.row['operation_id']
            def lost(registry,identity,*args,**kwargs):
                result=reserve(registry,identity,*args,**kwargs)
                if identity==operation:raise OSError('synthetic extra reservation reply lost')
                return result
            with patch.object(ledger,'reserve',side_effect=lost):
                with self.assertRaises(OSError):self.driver.apply(old)
            self.assertEqual((self.g.stops,self.starts,self.creates),(0,0,0))
            new=self.regrant(old,permit);result=self.driver.apply(new)
            self.assertEqual(result.observation.native_epoch,3)
            with ledger._write() as db:
                row=db.execute('SELECT epoch,state FROM capacity_claim WHERE operation_id=?',[operation]).fetchone()
                self.assertEqual(tuple(row),(new.row['root_epoch'],'active'))
            self.assertEqual((self.g.stops,self.starts,self.creates),(1,1,1))
        self.original_preserved()
