"""Six-step business original compensation inspection; real Root, mocked IO."""
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch
import uuid

import test_upgrade_business_chain as fixture
from tools.service_deployer.docker_service import DockerService
from tools.service_deployer.state import InstallConflict


class BusinessCompensationSceneTests(unittest.TestCase):
    def setUp(self):
        if 'observed_close' in self._testMethodName:
            self.prepare_observed_close();return
        self.b=fixture.UpgradeBusinessChainTests('test_chain_closes_before_stop_and_proves_drain_before_native')
        self.b.setUp();self.addCleanup(self.b.doCleanups);self.p=self.b.f;self.q=self.b.q
        def interrupted(execution):
            slot=self.p.resolve(execution)
            def verify(phase,**values):
                result=slot.verify(phase,**values)
                if phase=='after_start':raise OSError('owned candidate publication reply cut')
                return result
            return replace(slot,verify=verify)
        self.p.main.resolver.side_effect=interrupted
        self.failed=self.p.run_worker();self.assertEqual(self.failed['status'],'needs_recovery')
        self.parent=self.q._record(self.failed['id']);self.calls=list(self.p.main.calls)
        from tools.service_deployer.upgrade_storage import UpgradeBackupStorage
        storage=Mock(spec=UpgradeBackupStorage);storage.coordinator=self.q.coordinator
        storage.inspect_retained_compensation.return_value=self.p.f.registry;self.p.f.producer.storage=storage
        self.enterContext(patch('tools.service_deployer.upgrade_compensation_scene.retained_deployment_components',return_value=self.p.context))
        self.enterContext(patch('tools.service_deployer.upgrade_compensation_scene.LocalApplication',side_effect=self.p.application))
        self.enterContext(patch.object(DockerService,'health',new=lambda service,**kw:{
            'status':'ready' if service.image==self.p.context.service.image else 'unhealthy',
            'instance_id':service.instance_id,'release_digest':service.release.digest}))
        self.ops=self.q.compensations

    def prepare_observed_close(self):
        from test_upgrade_business_continuation import BusinessContinuationTests
        from tools.service_deployer.upgrade_continuation import ContinuedUpgradeExecution
        self.c=BusinessContinuationTests('test_lost_close_continues_without_reclose_and_keeps_original_null_receipt')
        self.c.setUp();self.addCleanup(self.c.doCleanups);self.p=self.c.p;self.q=self.c.q
        self.c.continue_original()
        with patch.object(ContinuedUpgradeExecution,'publish',side_effect=OSError('candidate publication interrupted')):
            self.assertEqual(self.c.n.requests.run_next()['status'],'failed')
        self.parent=self.q._record(self.c.n.original['id']);self.failed=self.q._public(self.parent)
        self.calls=list(self.p.main.calls)
        self.p.f.producer.storage.inspect_retained_compensation.return_value=self.p.f.registry
        self.enterContext(patch('tools.service_deployer.upgrade_compensation_scene.retained_deployment_components',return_value=self.p.context))
        self.enterContext(patch('tools.service_deployer.upgrade_compensation_scene.LocalApplication',side_effect=self.p.application))
        self.enterContext(patch.object(DockerService,'health',new=lambda service,**kw:{
            'status':'ready' if service.image==self.p.context.service.image else 'unhealthy',
            'instance_id':service.instance_id,'release_digest':service.release.digest}))
        def inventory(*args,**values):
            auxiliary={'4'*64:('exited',False),'5'*64:('exited',False)}
            auxiliary.update({r['Id']:(r['State']['Status'],r['State']['Running']) for r in self.c.n.states.values()})
            rows=list(self.p.inventory(*args,**{**values,'expected_ids':frozenset(set(values['expected_ids'])-set(auxiliary))}).observe().containers)
            # These are the actual fixture children, not filtered by expected
            # IDs: an omitted owned query must be an inventory mismatch.
            rows.extend(SimpleNamespace(container_id=i,status=s,running=running) for i,(s,running) in auxiliary.items())
            return SimpleNamespace(observe=lambda:SimpleNamespace(containers=tuple(rows)))
        self.enterContext(patch('tools.service_deployer.upgrade_resources.DeploymentContainerInventory',side_effect=inventory))
        self.ops=self.q.compensations

    def claim(self,permit):
        deployment=self.parent['deployment_id'];binding={'actor_digest':'c'*64,'session_digest':'d'*64}
        plan=self.ops.propose(str(uuid.uuid4()),self.parent['id'],deployment,self.parent['epoch'],
            confirmation='COMPENSATE ORIGINAL UPGRADE',**binding)
        epoch=self.ops.maintenance_epoch(plan['id'],**binding)
        grant=self.ops.authorize(str(uuid.uuid4()),plan['id'],epoch,
            confirmation='AUTHORIZE ORIGINAL COMPENSATION',**binding)
        return self.ops.claim(grant['id'],permit=permit)

    def inspector(self):
        from tools.service_deployer.upgrade_compensation_scene import CompensationSceneInspector
        return CompensationSceneInspector(self.q,self.p.resumes,self.p.f.producer)

    def unchanged(self):
        self.assertEqual(self.q._record(self.parent['id']),self.parent)
        self.assertEqual(self.p.main.calls,self.calls)

    def test_readonly_compensation_scene_includes_both_original_business_children(self):
        with self.q.coordinator.exclusive_operation() as permit:
            scene=self.inspector().inspect(self.claim(permit))
        self.assertEqual(scene.observation.resources,7+bool(self.p.context.version.restore_id))
        self.assertEqual(scene.observation.target_state,'running');self.unchanged()

    def test_changed_original_business_child_blocks_complete_scene(self):
        with self.q.coordinator.exclusive_operation() as permit:
            execution=self.claim(permit);self.b.finished.remove('close')
            with self.assertRaises(ValueError):self.inspector().inspect(execution)
        self.unchanged()

    def test_incomplete_business_write_contract_cannot_create_intent(self):
        with self.q.coordinator.exclusive_operation() as permit:
            execution=self.claim(permit)
            with self.assertRaises(InstallConflict):execution.intent('database',{})
            self.assertIsNone(execution.step('database'))
        self.unchanged()

    def test_observed_close_query_is_in_compensation_census_without_filling_old_result(self):
        with self.q.coordinator.exclusive_operation() as permit:
            scene=self.inspector().inspect(self.claim(permit))
        probes={r['Id'] for r in self.c.n.states.values()}
        self.assertEqual(set(scene.observation.inspection_ids),probes)
        self.assertEqual(scene.observation.resources,8+bool(self.p.context.version.restore_id))
        with self.q.store._write() as db:
            self.assertIsNone(db.execute("SELECT result_doc FROM application_upgrade_step WHERE request_id=? AND step='business_close'",[self.parent['id']]).fetchone()[0])
        self.unchanged()

    def test_observed_close_query_capacity_is_rechecked_after_complete_scene(self):
        with self.q.coordinator.exclusive_operation() as permit:
            scene=self.inspector().inspect(self.claim(permit))
            with self.q.coordinator.capacity._write() as db:
                db.execute('UPDATE capacity_claim SET state=? WHERE operation_id=?',['active',next(iter(self.c.n.states))])
            with self.assertRaises(ValueError):scene.evidence.check()
        self.unchanged()

    def test_observed_close_publication_material_binds_the_finished_query_owner(self):
        from tools.service_deployer.upgrade_compensation_publication import CompensationPublicationRecords
        with self.q.coordinator.exclusive_operation() as permit:
            execution=self.claim(permit);self.inspector().inspect(execution)
            records=CompensationPublicationRecords(self.ops)
            plan=execution.check()
            with self.q.store._write() as db:before=records.freeze(db,plan)[0]
            with self.q.coordinator.capacity._write() as db:
                db.execute('UPDATE capacity_claim SET token_hash=? WHERE operation_id=?',
                    ['f'*64,next(iter(self.c.n.states))])
            with self.q.store._write() as db:after=records.freeze(db,plan)[0]
            self.assertNotEqual(before,after,'publication must freeze the exact original business query capacity owner')
        self.unchanged()

    def test_observed_close_publication_refuses_reopened_query_capacity(self):
        from tools.service_deployer.upgrade_compensation_publication import CompensationPublicationRecords
        with self.q.coordinator.exclusive_operation() as permit:
            execution=self.claim(permit);self.inspector().inspect(execution)
            records=CompensationPublicationRecords(self.ops)
            plan=execution.check()
            with self.q.coordinator.capacity._write() as db:
                db.execute('UPDATE capacity_claim SET state=? WHERE operation_id=?',
                    ['active',next(iter(self.c.n.states))])
            with self.assertRaises(ValueError),self.q.store._write() as db:records.freeze(db,plan)
        self.unchanged()

    def test_observed_close_retained_compensation_ids_include_business_children(self):
        from tools.service_deployer.retained_compensations import resource_ids
        from tools.service_deployer.upgrade_recovery import STEPS
        with self.q.coordinator.exclusive_operation() as permit:
            scene=self.inspector().inspect(self.claim(permit))
            steps={name:scene.evidence.step(name) for name in STEPS if scene.evidence.step(name) is not None}
            frame=SimpleNamespace(original_steps=steps,steps={'database':{'container_id':'f'*64}},
                original_children=(),queries=(),attempts=(),original_business_children=scene.evidence._business_children(),business_steps=())
            actual=set(resource_ids(frame,self.p.context.version))
        expected={self.p.context.version.container_id,'f'*64}
        expected.update(steps[name]['container_id'] for name in ('backup','business_close','business_pause','database','new_application'))
        expected.update(row['Id'] for row in self.c.n.states.values())
        self.assertEqual(actual,expected);self.unchanged()

    def test_observed_close_original_business_history_proves_physical_children(self):
        from tools.service_deployer.retained_upgrades import _business_resources
        from tools.service_deployer.application_upgrades import authenticated_upgrade_step
        with self.q.coordinator.exclusive_operation() as permit:
            scene=self.inspector().inspect(self.claim(permit));evidence=scene.evidence
            with self.q.store._write() as db:
                steps={name:authenticated_upgrade_step(self.q,db,self.parent,name) for name in ('business_close','business_pause')}
            release,runtime=self.q.catalog.driver(evidence.approval)
            from tools.service_deployer.managed_application_upgrade import ManagedApplicationUpgrade
            from tools.service_deployer.secrets_store import DeploymentSecrets
            driver=ManagedApplicationUpgrade._service(self.p.context.service,release,runtime)
            saved=DeploymentSecrets(self.q.store,self.q.coordinator.key).get('application-upgrade-env:'+self.parent['id'])
            with patch('tools.service_deployer.retained_upgrades.BusinessMaintenanceJob',side_effect=self.c.business):
                states,names=_business_resources(self.q,self.parent,steps,driver,evidence.transition,saved['migration'])
            self.assertEqual(set(states),{steps[name]['container_id'] for name in steps})
            self.assertEqual(len(names),2)
            def restarted(*args,**values):
                job=self.c.business(*args,**values)
                if values['action']=='close':
                    row={'Id':steps['business_close']['container_id'],'State':{'Status':'running','Running':True}}
                    job.inspected=Mock(return_value=row);job.inspected_terminal=Mock(return_value=row)
                return job
            with patch('tools.service_deployer.retained_upgrades.BusinessMaintenanceJob',side_effect=restarted),self.assertRaises(ValueError):
                _business_resources(self.q,self.parent,steps,driver,evidence.transition,saved['migration'])
        self.unchanged()
