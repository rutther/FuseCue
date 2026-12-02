"""Original business lost-reply continuation; real Root/ledger, mocked IO."""
import hashlib
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch
import uuid

import test_upgrade_business_inspection as fixture
from tools.service_deployer.business_maintenance_job import BusinessMaintenanceJob


class BusinessContinuationTests(unittest.TestCase):
    def setUp(self):
        pause='pause' in self._testMethodName
        name=('test_missing_pause_receipt_uses_closed_observation_plus_quiescence_without_forged_result' if pause else
              'test_full_readonly_phase_uses_recorded_close_and_counts_its_probe_without_backfill')
        self.n=fixture.UpgradeBusinessInspectionTests(name);self.n.setUp();self.addCleanup(self.n.doCleanups)
        self.p=self.n.p;self.q=self.n.q;self.pause_created=False;self.pause_done=False
        self.n.requests.inspector=self.n.phase_inspector()
        from tools.service_deployer.upgrade_continuation import UpgradeContinuation
        self.n.requests.continuation=UpgradeContinuation(self.q,self.p.resumes,self.p.f.producer)
        self.enterContext(patch('tools.service_deployer.upgrade_continuation.retained_restored_components',return_value=self.n.context))
        self.enterContext(patch('tools.service_deployer.upgrade_continuation.LocalApplication',side_effect=self.p.application))
        self.enterContext(patch('tools.service_deployer.upgrade_continuation.UpgradeJob',side_effect=self.p.native_job))
        self.enterContext(patch('tools.service_deployer.business_maintenance_job.BusinessMaintenanceJob',side_effect=self.business))
        self.enterContext(patch('tools.service_deployer.upgrade_resources.BusinessMaintenanceJob',side_effect=self.business))
        def inventory(*args,**values):
            auxiliary={'4'*64:('exited',False)}
            if self.n.scene_action=='pause' or self.pause_created:
                auxiliary['5'*64]=('exited' if self.n.scene_action=='pause' or self.pause_done else 'created',False)
            auxiliary.update({r['Id']:(r['State']['Status'],r['State']['Running']) for r in self.n.states.values()})
            ids=values['expected_ids']
            rows=list(self.p.inventory(*args,**{**values,'expected_ids':frozenset(set(ids)-set(auxiliary))}).observe().containers)
            rows.extend(SimpleNamespace(container_id=i,status=auxiliary[i][0],running=auxiliary[i][1]) for i in ids if i in auxiliary)
            return SimpleNamespace(observe=lambda:SimpleNamespace(containers=tuple(rows)))
        self.enterContext(patch('tools.service_deployer.upgrade_resources.DeploymentContainerInventory',side_effect=inventory))
        from tools.service_deployer.upgrade_resources import UpgradePhaseResources
        verify=UpgradePhaseResources.verify
        self.observed_states=[];validate=UpgradePhaseResources._state
        def state(row,identity,status):
            self.observed_states.append((row,identity,status));return validate(row,identity,status)
        self.enterContext(patch.object(UpgradePhaseResources,'_state',staticmethod(state)))
        def observe(observer,phase,**values):
            self.p.phase=phase
            return verify(observer,phase,**values)
        self.enterContext(patch.object(UpgradePhaseResources,'verify',observe))
        self.business_calls=[]

    def business(self,service,transition,*,action,inspection_id=None,attempt_id=None):
        if action=='restore':return BusinessMaintenanceJob(service,transition,action=action,attempt_id=attempt_id)
        if action=='inspect' or self.n.scene_action=='pause' or action=='close':
            result=self.n.job(service,transition,action=action,inspection_id=inspection_id)
            if action!='inspect':
                result.start_existing=Mock(side_effect=AssertionError('never replay exited original business child'))
                result.run=Mock(side_effect=AssertionError('never create another original business child'))
            return result
        self.assertEqual(action,'pause')
        job=BusinessMaintenanceJob(service,transition,action=action)
        def state(**kw):return {'Id':'5'*64,'State':{'Status':'exited' if self.pause_done else 'created','Running':False,'ExitCode':0}}
        job.inspected=Mock(side_effect=state);job.inspected_terminal=Mock(side_effect=state)
        def run(environment,*,on_created):
            self.pause_created=True;on_created('5'*64);self.pause_done=True;self.business_calls.append('pause')
            return {'maintenance':{**self.n.value,'state':'paused','replayed':False}}
        job.run=Mock(side_effect=run)
        return job

    def continue_original(self):
        return self.n.requests.submit(str(uuid.uuid4()),self.n.original['id'],self.n.context.version.deployment_id,
            self.n.before['epoch'],actor_digest='e'*64,session_digest='f'*64,
            confirmation='CONTINUE ORIGINAL UPGRADE',action='continue-original')

    def assert_published_pending(self,step):
        before=list(self.p.main.calls);queued=self.continue_original();done=self.n.requests.run_next()
        self.assertEqual((done['id'],done['status']),(queued['id'],'succeeded'),(done,self.observed_states[-1:]))
        self.assertEqual(done['result']['stage'],'published');self.assertEqual(done['result']['next_action'],'restore-business')
        parent=self.q._record(self.n.original['id']);self.assertTrue(self.q._public(parent)['maintenance_pending'])
        self.assertEqual(self.n.ledger.summary()['active_operations'],1)
        self.assertEqual(self.q.versions.head(parent['deployment_id'])['version']['generation_id'],parent['id'])
        with self.q.store._write() as db:
            raw=db.execute('SELECT result_doc FROM application_upgrade_step WHERE request_id=? AND step=?',[parent['id'],step]).fetchone()
            self.assertIsNone(raw[0])
        return before

    def test_lost_close_continues_without_reclose_and_keeps_original_null_receipt(self):
        before=self.assert_published_pending('business_close')
        self.assertEqual(self.business_calls,['pause']);self.assertEqual(self.p.main.calls,before+['stop','native','start'])

    def test_lost_pause_uses_quiescence_without_replay_or_forged_paused_receipt(self):
        before=self.assert_published_pending('business_pause')
        self.assertEqual(self.business_calls,[]);self.assertEqual(self.p.main.calls,before+['native','start'])

    def test_published_history_keeps_business_query_and_missing_original_receipt(self):
        self.assert_published_pending('business_close')
        from tools.service_deployer.application_versions import ApplicationVersion
        from tools.service_deployer.retained_upgrades import retained_resource_ids
        version=ApplicationVersion(**self.q.versions.head(self.n.context.version.deployment_id)['version'])
        probes={r['Id'] for r in self.n.states.values()}
        self.assertTrue(probes);self.assertTrue(probes<=set(retained_resource_ids(self.q.coordinator,version)))

    def observe_published_physical_history(self):
        self.assert_published_pending('business_close')
        from tools.service_deployer.application_versions import ApplicationVersion
        from tools.service_deployer.managed_application_upgrade import ManagedApplicationUpgrade
        from tools.service_deployer.secrets_store import DeploymentSecrets
        from tools.service_deployer.retained_upgrades import inspect_retained_upgrades
        version=ApplicationVersion(**self.q.versions.head(self.n.context.version.deployment_id)['version'])
        release,runtime=self.q.catalog._pair(version.release_digest)
        context=replace(self.n.context,version=version,
            service=ManagedApplicationUpgrade._service(self.n.context.service,release,runtime,generation=version.generation_id),
            paths={**self.n.context.paths,'service-control':self.n.context.service.root},
            environments={k:{**v,'CONVERSATIONS_RELEASE_DIGEST':release.digest} for k,v in self.n.context.environments.items()})
        DeploymentSecrets(self.q.store,self.q.coordinator.key).get_or_create('restore-env:'+version.restore_id,
            lambda:self.n.context.environments)
        prefix='tools.service_deployer.retained_upgrades.'
        for name,method in (('current_environments',lambda *a,**kw:self.n.context.environments),
                ('BackupJob',self.p.backup_job),('UpgradeJob',self.p.inspected_job),
                ('LocalApplication',self.p.application),('BusinessMaintenanceJob',self.business)):
            self.enterContext(patch(prefix+name,side_effect=method))
        with self.q.coordinator.exclusive_operation() as permit:
            proof=inspect_retained_upgrades(self.q.coordinator,self.q.catalog,context,permit=permit)
        self.assertTrue({r['Id'] for r in self.n.states.values()}<=set(proof.states))
        self.assertEqual(len(proof.states),6)
        return proof

    def test_published_physical_history_keeps_query_and_verifies_observed_postcondition(self):
        self.observe_published_physical_history()

    def test_published_retained_proof_rechecks_business_query_capacity(self):
        proof=self.observe_published_physical_history()
        with self.n.ledger._write() as db:
            db.execute('DELETE FROM capacity_claim WHERE operation_id IN (SELECT operation_id FROM capacity_claim WHERE operation_id!=?)',
                [self.n.original['id']])
        with self.q.coordinator.exclusive_operation() as permit:
            with self.assertRaises(ValueError):proof.check(permit=permit)

    def test_lost_close_restores_with_new_scope_then_releases_original_capacity(self):
        self.assert_published_pending('business_close')
        from tools.service_deployer.upgrade_authority import UpgradeAuthority
        from tools.service_deployer.application_versions import ApplicationVersion
        from tools.service_deployer.managed_application_upgrade import ManagedApplicationUpgrade
        from tools.service_deployer.published_business_steps import PublishedBusinessSteps
        from tools.service_deployer.upgrade_capacity import UpgradeCapacity
        head=self.q.versions.head(self.n.context.version.deployment_id);version=ApplicationVersion(**head['version'])
        target,runtime=self.q.catalog._pair(version.release_digest)
        context=replace(self.n.context,version=version,
            service=ManagedApplicationUpgrade._service(self.n.context.service,target,runtime,generation=version.generation_id),
            paths={**self.n.context.paths,'service-control':self.n.context.service.root})
        parent=self.q._record(self.n.original['id']);approval=self.q.catalog.driver(self.n.executions[-1].approval)
        driver=ManagedApplicationUpgrade._service(self.n.context.service,*approval)
        self.q.authority=UpgradeAuthority(self.q.coordinator)
        ticket=self.q.authority.issue({'deployment_id':version.deployment_id,'head_fingerprint':head['fingerprint'],
            'source_release':version.release_digest,'target_release':version.release_digest,'original_id':parent['id'],
            'actions':['cleanup','restore_business']})
        binding=self.q.authority.redeem(ticket['token'],client_uid=1000,actor_hint='c'*64,session_hint='d'*64)
        requests=self.q.published_cleanup;requests.driver=Mock()
        def restore(e):
            steps=PublishedBusinessSteps(e,driver,components=context)
            steps.intent('restore');steps.observe('restore','b'*64)
            steps.result('restore',{**self.n.value,'state':'restored','replayed':False,
                'release_digest':steps.transition.to_release,'epoch':steps.transition.to_epoch})
            UpgradeCapacity.finish_published(self.q,parent['id'],self.n.registry,permit=e.permit,
                actor_digest=e.row['actor_hash'],session_digest=e.row['session_hash'],verify_current=lambda v:{
                    'head_fingerprint':head['fingerprint'],'container_id':v.container_id,
                    'release_digest':v.release_digest,'native_epoch':v.pg_epoch,'resources_unchanged':True})
        failures=[]
        def work(e):
            try:restore(e)
            except Exception as error:
                import traceback
                failures.append((type(error).__name__,str(error),traceback.extract_tb(error.__traceback__)[-1]));raise
        requests.driver.execute.side_effect=work
        requests.submit(str(uuid.uuid4()),parent['id'],parent['deployment_id'],expected_epoch=version.root_epoch,
            confirmation='FINISH PUBLISHED UPGRADE',**{k:binding[k] for k in ('actor_digest','session_digest')})
        self.assertEqual(requests.run_next()['status'],'succeeded',failures)
        self.assertFalse(self.q._public(self.q._record(parent['id']))['maintenance_pending'])
        self.assertEqual(self.n.ledger.summary()['active_operations'],0)
        with self.q.store._write() as db:
            self.assertIsNone(db.execute("SELECT result_doc FROM application_upgrade_step WHERE request_id=? AND step='business_close'",[parent['id']]).fetchone()[0])
