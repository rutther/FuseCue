"""Original compensation scene; real Root/grants, mocked Docker and native IO."""
from types import SimpleNamespace
import importlib.util,unittest,uuid
from unittest.mock import patch

import test_upgrade_reconciliation as fixture
from tools.service_deployer.application_upgrades import UpgradeExecution
from tools.service_deployer.docker_service import DockerService
from tools.service_deployer.state import InstallConflict
from tools.service_deployer.upgrade_recovery import UpgradeRecoveryExecution


class CompensationSceneTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('tools.service_deployer.upgrade_compensation_scene'))
        self.prepare()

    def prepare(self,*,lost=False):
        self.f=fixture.UpgradeReconciliationTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.f.cut='after_start';self.p=self.f.p;self.q=self.f.q
        if lost:
            with patch.object(UpgradeExecution,'native_result',side_effect=OSError('synthetic original native result lost')):
                self.failed=self.p.run_worker()
        else:self.failed=self.p.run_worker()
        self.assertEqual(self.failed['status'],'needs_recovery');self.assertTrue(self.p.native_finished)
        self.ops=self.q.compensations;self.deployment=self.p.context.version.deployment_id
        self.f.storage.inspect_retained_compensation.return_value=self.p.f.registry
        self.enterContext(patch('tools.service_deployer.upgrade_compensation_scene.retained_deployment_components',return_value=self.p.context))
        self.parent=self.q._record(self.failed['id']);self.head=self.q.versions.head(self.deployment)
        self.calls=list(self.p.main.calls);self.capacity=self.p.f.ledger.summary();self.target_state='running';self.foreign=False
        self.native=[]
        def native(*args,**values):
            self.assertEqual(values['side'],'after');self.native.append(values['quiescent'])
            return SimpleNamespace(epoch=2)
        self.p.native.side_effect=native
        def app(service):
            result=self.p.application(service)
            if service.image!=self.p.context.service.image:
                result.inspect.side_effect=lambda *a,**kw:{'Id':'8'*64,'State':{'Status':self.target_state,'Running':self.target_state=='running'}}
            return result
        self.enterContext(patch('tools.service_deployer.upgrade_resources.LocalApplication',side_effect=app))
        self.enterContext(patch('tools.service_deployer.upgrade_compensation_scene.LocalApplication',side_effect=app))
        def inventory(*args,**values):
            observed=self.p.inventory(*args,**values).observe()
            rows=[SimpleNamespace(container_id=r.container_id,status=self.target_state,running=self.target_state=='running')
                if r.container_id=='8'*64 else r for r in observed.containers]
            if self.foreign:rows.append(SimpleNamespace(container_id='f'*64,status='exited',running=False))
            return SimpleNamespace(observe=lambda:SimpleNamespace(containers=tuple(rows)))
        self.enterContext(patch('tools.service_deployer.upgrade_resources.DeploymentContainerInventory',side_effect=inventory))
        self.enterContext(patch.object(DockerService,'health',new=lambda service,**kw:
            {'status':'ready' if service.image==self.p.context.service.image else 'unhealthy',
             'instance_id':service.instance_id,'release_digest':service.release.digest}))

    def claim(self,permit):
        plan=self.ops.propose(str(uuid.uuid4()),self.failed['id'],self.deployment,self.failed['epoch'],
            actor_digest='c'*64,session_digest='d'*64,confirmation='COMPENSATE ORIGINAL UPGRADE')
        epoch=self.ops.maintenance_epoch(plan['id'],actor_digest='c'*64,session_digest='d'*64)
        grant=self.ops.authorize(str(uuid.uuid4()),plan['id'],epoch,actor_digest='c'*64,session_digest='d'*64,
            confirmation='AUTHORIZE ORIGINAL COMPENSATION')
        return self.ops.claim(grant['id'],permit=permit)

    def inspector(self):
        from tools.service_deployer.upgrade_compensation_scene import CompensationSceneInspector
        return CompensationSceneInspector(self.q,self.p.resumes,self.p.f.producer)

    def unchanged(self):
        self.assertEqual(self.q._record(self.failed['id']),self.parent)
        self.assertEqual(self.q.versions.head(self.deployment),self.head)
        self.assertEqual(self.p.main.calls,self.calls);self.assertEqual(self.p.f.ledger.summary(),self.capacity)

    def test_unhealthy_running_target_is_observed_without_publishing_or_replaying(self):
        with self.q.coordinator.exclusive_operation() as permit:
            execution=self.claim(permit);scene=self.inspector().inspect(execution)
            self.assertEqual(scene.observation.target_state,'running');self.assertEqual(scene.observation.native_epoch,2)
            self.assertEqual(scene.original_receipt,self.parent_receipt())
            self.assertNotIsInstance(scene.evidence,UpgradeRecoveryExecution)
            self.assertEqual(scene.observation.operation_id,execution.row['operation_id'])
            self.assertTrue(all(v is False for v in self.native));scene.evidence.check()
        self.unchanged()

    def parent_receipt(self):
        from tools.service_deployer.application_upgrades import authenticated_upgrade_step
        with self.q.store._write() as db:return authenticated_upgrade_step(self.q,db,self.parent,'database')['result']

    def test_exited_target_requires_quiescence_and_keeps_its_original_cid(self):
        self.target_state='exited'
        with self.q.coordinator.exclusive_operation() as permit:
            scene=self.inspector().inspect(self.claim(permit))
            self.assertEqual((scene.observation.target_id,scene.observation.target_state),('8'*64,'exited'))
            self.assertTrue(all(self.native))
        self.unchanged()

    def test_created_target_is_not_started_by_scene_inspection(self):
        self.target_state='created'
        with self.q.coordinator.exclusive_operation() as permit:
            scene=self.inspector().inspect(self.claim(permit))
            self.assertEqual(scene.observation.target_state,'created');self.assertTrue(all(self.native))
        self.unchanged()

    def test_normal_after_start_still_requires_health_and_rejects_bypass_arguments(self):
        from tools.service_deployer.upgrade_resources import UpgradePhaseResources
        with self.q.coordinator.exclusive_operation() as permit:
            scene=self.inspector().inspect(self.claim(permit))
            observer=UpgradePhaseResources(scene.evidence,self.p.resumes,scene.components,self.p.f.producer,scene.registry)
            values={'release_digest':scene.evidence.approval.to_release,'pg_epoch':2,'job_id':'7'*64,'application_id':'8'*64}
            with self.assertRaises(ValueError):observer.verify('after_start',**values)
            with self.assertRaises(ValueError):observer.verify('after_start',compensation=True,**values)
        self.unchanged()

    def test_unknown_stopped_container_blocks_compensation_scene(self):
        self.foreign=True
        with self.q.coordinator.exclusive_operation() as permit,self.assertRaises(ValueError):
            self.inspector().inspect(self.claim(permit))
        self.unchanged()

    def test_missing_root_native_result_needs_a_real_completed_probe(self):
        self.doCleanups()
        self.prepare(lost=True)
        with self.q.coordinator.exclusive_operation() as permit,self.assertRaisesRegex(ValueError,'原生核对'):
            self.inspector().inspect(self.claim(permit))
        self.unchanged()


class CompletedProbeSceneTests(unittest.TestCase):
    def inspect_existing(self,*,missing_ledger=False):
        import test_upgrade_native_inspection as native_fixture
        from tools.service_deployer.upgrade_compensation_scene import CompensationSceneInspector
        f=native_fixture.UpgradeNativeInspectionTests();f.setUp();self.addCleanup(f.doCleanups)
        query=f.submit();self.assertEqual(f.requests.run_next()['status'],'succeeded')
        self.assertEqual(f.started,1)
        q=f.q;ops=q.compensations;deployment=f.context.version.deployment_id
        plan=ops.propose(str(uuid.uuid4()),f.failed['id'],deployment,f.failed['epoch'],
            actor_digest='e'*64,session_digest='f'*64,confirmation='COMPENSATE ORIGINAL UPGRADE')
        epoch=ops.maintenance_epoch(plan['id'],actor_digest='e'*64,session_digest='f'*64)
        grant=ops.authorize(str(uuid.uuid4()),plan['id'],epoch,actor_digest='e'*64,session_digest='f'*64,
            confirmation='AUTHORIZE ORIGINAL COMPENSATION')
        f.p.f.producer.storage.inspect_retained_compensation.return_value=f.registry
        if missing_ledger:
            with f.ledger._write() as db:db.execute('DELETE FROM capacity_claim WHERE operation_id=?',[query['id']])
        def inventory(*args,**values):
            extra={row['Id']:row for row in f.states.values()}
            base=f.p.inventory(*args,**{**values,'expected_ids':values['expected_ids']-set(extra)}).observe()
            rows=list(base.containers)
            rows.extend(SimpleNamespace(container_id=identity,status=extra[identity]['State']['Status'],
                running=extra[identity]['State']['Running']) for identity in values['expected_ids']&set(extra))
            return SimpleNamespace(observe=lambda:SimpleNamespace(containers=tuple(rows)))
        with patch('tools.service_deployer.upgrade_compensation_scene.retained_deployment_components',return_value=f.context),patch(
                'tools.service_deployer.retained_upgrades.UpgradeJob',side_effect=f.job),patch(
                'tools.service_deployer.upgrade_compensation_scene.UpgradeJob',side_effect=f.job),patch(
                'tools.service_deployer.upgrade_resources.UpgradeJob',side_effect=f.job),patch(
                'tools.service_deployer.upgrade_resources.DeploymentContainerInventory',side_effect=inventory):
            with q.coordinator.exclusive_operation() as permit:
                execution=ops.claim(grant['id'],permit=permit)
                scene=CompensationSceneInspector(q,f.p.resumes,f.p.f.producer).inspect(execution)
                self.assertEqual(scene.observation.native_epoch,2)
                self.assertEqual(scene.observation.inspection_ids,(f.states[query['id']]['Id'],))
        self.assertEqual(f.started,1)
        with q.store._write() as db:
            self.assertIsNone(db.execute("SELECT result_doc FROM application_upgrade_step WHERE request_id=? AND step='database'",[f.failed['id']]).fetchone()[0])
            self.assertEqual(db.execute('SELECT count(*) FROM application_upgrade_recovery').fetchone()[0],1)

    def test_completed_real_probe_contract_is_reused_under_new_authority_without_fake_recovery_row(self):
        self.inspect_existing()

    def test_completed_probe_without_original_capacity_receipt_cannot_be_adopted(self):
        with self.assertRaises(ValueError):self.inspect_existing(missing_ledger=True)
