"""Compensating application generation; real Root/ledger, mocked PG/Docker."""
import importlib.util,unittest
from types import SimpleNamespace
from unittest.mock import Mock,patch

import test_upgrade_compensation_native as fixture
from tools.service_deployer.capacity import CapacityError
from tools.service_deployer.docker_service import DockerService
from tools.service_deployer.secrets_store import DeploymentSecrets
from tools.service_deployer.state import InstallConflict


class CompensationApplicationTests(unittest.TestCase):
    def setUp(self):
        self.prepare_fixture()

    def prepare_fixture(self,*,native=None):
        self.assertIsNotNone(importlib.util.find_spec('tools.service_deployer.upgrade_compensation_application'))
        from tools.service_deployer.upgrade_compensation_application import CompensationApplicationDriver
        self.n=fixture.CompensationNativeTests() if native is None else native
        if native is None:self.n.setUp();self.addCleanup(self.n.doCleanups)
        self.q=self.n.q;self.operation=None;self.actual=None;self.starts=0;self.creates=0;self.cut=None
        self.unhealthy=False;self.foreign=False;self.services=[];self.environments=[];self.health_calls=0;self.late_unhealthy_at=None
        import tools.service_deployer.upgrade_resources as resources
        previous=resources.LocalApplication
        self.enterContext(patch('tools.service_deployer.upgrade_compensation_application.require_root'))
        self.enterContext(patch('tools.service_deployer.upgrade_compensation_application.LocalApplication',side_effect=self.application))
        self.enterContext(patch.object(resources,'LocalApplication',side_effect=lambda service:
            self.application(service) if self.operation is not None and service.generation_id==self.operation else previous(service)))
        inventory=resources.DeploymentContainerInventory
        def all_resources(*args,**values):
            ids={self.actual['Id']} if self.actual else set()
            base=inventory(*args,**{**values,'expected_ids':values['expected_ids']-ids}).observe()
            rows=list(base.containers)
            if self.actual:rows.append(SimpleNamespace(container_id=self.actual['Id'],status=self.actual['State']['Status'],running=self.actual['State']['Running']))
            return SimpleNamespace(observe=lambda:SimpleNamespace(containers=tuple(rows)))
        self.enterContext(patch.object(resources,'DeploymentContainerInventory',side_effect=all_resources))
        previous_native=self.n.f.p.native.side_effect
        def native(*args,**values):
            if self.actual and self.actual['State']['Running'] and args[3].request_id==self.operation:
                self.assertEqual(values,{'side':'after','quiescent':False})
                return SimpleNamespace(epoch=3)
            return previous_native(*args,**values)
        self.n.f.p.native.side_effect=native
        previous_health=DockerService.health
        def health(service,**values):
            if self.operation is not None and service.generation_id==self.operation:
                self.assertEqual(values['container_id'],self.actual['Id'])
                self.health_calls+=1
                return {'status':'unhealthy' if self.unhealthy or self.health_calls==self.late_unhealthy_at else 'ready',
                    'instance_id':service.instance_id,'release_digest':service.release.digest}
            return previous_health(service,**values)
        self.enterContext(patch.object(DockerService,'health',new=health))
        self.driver=CompensationApplicationDriver(self.n.driver)

    def application(self,service):
        self.services.append(service);app=Mock()
        def inspect(environment,**kwargs):
            self.environments.append(dict(environment));return self.actual
        app.inspect.side_effect=inspect
        def finish(environment,identity,check_current):
            check_current();self.starts+=1;self.actual['State'].update(Status='running',Running=True)
            if self.cut=='reply':raise OSError('synthetic application start reply lost')
            return {'container_id':identity,'health':service.health(container_id=identity),'loopback_port':service.loopback_port}
        def fresh(environment,*,check_current,on_created):
            check_current();self.creates+=1
            self.actual={'Id':'c'*64,'RestartCount':0,'State':{'Status':'created','Running':False,'Pid':0,'StartedAt':'0001-01-01T00:00:00Z'}}
            if self.foreign:self.n.f.foreign=True
            on_created(self.actual['Id'])
            if self.cut=='created':raise OSError('synthetic application interrupted before start')
            return finish(environment,self.actual['Id'],check_current)
        def existing(environment,identity,*,check_current,before_start):
            self.assertEqual((self.actual['Id'],self.actual['State']['Status']),(identity,'created'))
            check_current();before_start(identity);return finish(environment,identity,check_current)
        app.start_new.side_effect=fresh;app.start_existing.side_effect=existing;return app

    def prepare(self,permit,*,native=True):
        e=self.n.f.claim(permit);self.operation=e.row['operation_id']
        if native:self.n.driver.apply(e)
        return e

    def start(self,e):return self.driver.start(e)

    def preserved(self):self.n.original_preserved()

    def test_new_healthy_generation_uses_original_image_and_data_without_restarting_old_cid_or_publishing(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.prepare(permit);scene=self.start(e)
            self.assertEqual(scene.observation.compensated_application_id,'c'*64)
            self.assertEqual(scene.observation.compensated_application_state,'running')
            self.assertEqual(scene.observation.native_epoch,3)
            self.assertEqual(e.step('application')['result'],{'container_id':'c'*64,'health':self.services[-1].health(container_id='c'*64)})
            old=self.n.f.p.context.service
            self.assertTrue(all(s.image==old.image and s.generation_id==self.operation and s.name!=old.name for s in self.services))
            self.assertTrue(all(v==self.n.f.p.context.environments['runtime'] for v in self.environments))
            self.start(e);self.assertEqual((self.starts,self.creates,self.n.starts),(1,1,1))
            self.assertEqual(self.n.f.p.f.ledger.summary()['active_operations'],3)
        self.preserved()

    def test_created_application_resumes_exact_original_cid_under_new_authority(self):
        self.cut='created'
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.prepare(permit)
            with self.assertRaises(OSError):self.start(old)
            self.assertEqual(old.step('application')['container_id'],'c'*64)
            new=self.n.regrant(old,permit);self.cut=None;self.start(new)
            self.assertEqual((self.starts,self.creates),(1,1))
            self.assertEqual(new.step('application')['result_grant'],new.row['id'])
            with self.assertRaises(InstallConflict):old.check()
        self.preserved()

    def test_running_application_after_reply_loss_is_reconciled_without_restart(self):
        self.cut='reply'
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.prepare(permit)
            with self.assertRaises(OSError):self.start(old)
            self.assertIsNone(old.step('application')['result'])
            new=self.n.regrant(old,permit);self.cut=None;self.start(new)
            self.assertEqual((self.starts,self.creates),(1,1));self.assertEqual(new.step('application')['result_grant'],new.row['id'])
        self.preserved()

    def test_unhealthy_running_application_cannot_be_recorded_as_healthy_or_restarted(self):
        self.unhealthy=True
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.prepare(permit)
            with self.assertRaises(ValueError):self.start(old)
            self.assertIsNone(old.step('application')['result'])
            new=self.n.regrant(old,permit)
            with self.assertRaises(ValueError):self.start(new)
            self.assertEqual((self.starts,self.creates),(1,1))
            self.unhealthy=False;self.start(new)
            self.assertEqual((self.starts,self.creates),(1,1))
        self.preserved()

    def test_lost_application_cid_is_not_adopted_by_name_or_recreated(self):
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.prepare(permit);observe=old.observe
            def lost(step,identity):
                if step=='application':raise OSError('synthetic application CID reply lost')
                return observe(step,identity)
            with patch.object(old,'observe',side_effect=lost):
                with self.assertRaises(OSError):self.start(old)
            new=self.n.regrant(old,permit)
            with self.assertRaises(ValueError):self.start(new)
            self.assertEqual((self.starts,self.creates),(0,1));self.assertIsNone(new.step('application')['container_id'])
        self.preserved()

    def test_capacity_refusal_precedes_application_intent_and_sealed_environment(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.prepare(permit)
            with patch.object(self.n.f.p.f.ledger,'_space',side_effect=CapacityError('synthetic full disk')):
                with self.assertRaises(CapacityError):self.start(e)
            self.assertIsNone(e.step('application'));self.assertEqual((self.starts,self.creates),(0,0))
            self.assertIsNone(DeploymentSecrets(self.q.store,self.q.coordinator.key).get('application-compensation-env:'+self.operation))
        self.preserved()

    def test_extra_metadata_admission_refusal_retains_only_intent_and_fresh_grant_can_continue(self):
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.prepare(permit);ledger=self.n.f.p.f.ledger;reserve=ledger.reserve
            def refuse(registry,identity,*args,**values):
                if identity not in (self.n.f.failed['id'],self.operation):raise CapacityError('synthetic application metadata admission refused')
                return reserve(registry,identity,*args,**values)
            with patch.object(ledger,'reserve',side_effect=refuse):
                with self.assertRaises(CapacityError):self.start(old)
            self.assertIsNone(old.step('application')['container_id']);self.assertEqual((self.starts,self.creates),(0,0))
            self.assertIsNone(DeploymentSecrets(self.q.store,self.q.coordinator.key).get('application-compensation-env:'+self.operation))
            new=self.n.regrant(old,permit);self.start(new)
            self.assertEqual((self.starts,self.creates),(1,1));self.assertIsNotNone(new.step('application')['result'])
        self.preserved()

    def test_exited_application_with_unknown_start_result_is_not_restarted(self):
        self.cut='reply'
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.prepare(permit)
            with self.assertRaises(OSError):self.start(old)
            self.actual['State'].update(Status='exited',Running=False)
            new=self.n.regrant(old,permit)
            with self.assertRaises(ValueError):self.start(new)
            self.assertEqual((self.starts,self.creates),(1,1));self.assertIsNone(new.step('application')['result'])
        self.preserved()

    def test_late_unknown_resource_blocks_start_after_create_and_retains_exact_child(self):
        self.foreign=True
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.prepare(permit)
            with self.assertRaises(ValueError):self.start(e)
            self.assertEqual((self.starts,self.creates),(0,1));self.assertEqual(e.step('application')['container_id'],'c'*64)
            self.assertIsNone(e.step('application')['result'])
        self.preserved()

    def test_missing_reverse_commit_does_not_implicitly_run_native_or_stop_an_application(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.prepare(permit,native=False)
            with self.assertRaises(ValueError):self.start(e)
            self.assertEqual((self.starts,self.creates,self.n.starts,self.n.g.stops),(0,0,0,0))
            self.assertIsNone(e.step('application'))
        self.preserved()

    def test_late_health_change_cannot_poison_the_immutable_application_result(self):
        self.late_unhealthy_at=3
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.prepare(permit)
            with self.assertRaises(ValueError):self.start(e)
            self.assertIsNone(e.step('application')['result'])
            self.late_unhealthy_at=None;self.start(e)
            self.assertEqual((self.starts,self.creates),(1,1))
            self.assertEqual(e.step('application')['result']['health']['status'],'ready')
        self.preserved()

    def test_running_reply_loss_can_save_health_result_without_readmitting_completed_write_space(self):
        self.cut='reply'
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.prepare(permit)
            with self.assertRaises(OSError):self.start(old)
            new=self.n.regrant(old,permit);self.cut=None
            with patch.object(self.n.f.p.f.ledger,'_space',side_effect=CapacityError('synthetic no future write space')):
                self.start(new)
            self.assertEqual((self.starts,self.creates),(1,1));self.assertIsNotNone(new.step('application')['result'])
            self.assertEqual(self.n.f.p.f.ledger.summary()['active_operations'],3)
        self.preserved()

    def test_foreign_application_metadata_capacity_owner_is_not_adopted_or_released(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.prepare(permit);self.start(e);identity=e.step('application')['contract']['capacity_id']
            with self.n.f.p.f.ledger._write() as db:
                db.execute('UPDATE capacity_claim SET token_hash=? WHERE operation_id=?',['f'*64,identity])
            with self.assertRaises(ValueError):self.start(e)
            self.assertEqual((self.starts,self.creates),(1,1));self.assertEqual(self.n.f.p.f.ledger.summary()['active_operations'],3)
        self.preserved()
