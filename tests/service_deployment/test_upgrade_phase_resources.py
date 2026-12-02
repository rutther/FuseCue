"""Real Root/ledger/archive composition; Docker/native transports are mocked."""
import importlib.util
import json
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch

import test_upgrade_backup as fixture
from tools.service_deployer.docker_service import DockerService
from tools.service_deployer.restore_resume import RestoreResumeRequests
from tools.service_deployer.retained_activation import CompletedActivation


class UpgradePhaseResourcesTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('tools.service_deployer.upgrade_resources'),
            'A real phase observer must inspect stopped old apps and original fixed jobs')
        from tools.service_deployer.upgrade_resources import UpgradePhaseResources
        self.Observer=UpgradePhaseResources
        self.f=fixture.UpgradeBackupTests('test_current_archive_receipt_and_private_keys_are_verified_before_backed_up')
        self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.main=self.f.f;self.q=self.f.q
        self.context=replace(self.f.context,database_id='a'*64,origin=SimpleNamespace(initial_version=self.f.original,target={}))
        self.resumes=Mock(spec=RestoreResumeRequests)
        self.resumes.restores=SimpleNamespace(coordinator=self.q.coordinator,store=self.q.store)
        self.resumes.store=self.q.store
        self.activation=Mock(spec=CompletedActivation);self.activation.container_id='6'*64;self.activation.name='original-activation'
        self.old_running=True;self.native_created=False;self.native_finished=False;self.new_created=False;self.new_running=False
        self.phase=None;self.phases=[];self.unknown_at=None;self.bad_native=False;self.bad_backup=False
        self.enterContext(patch('tools.service_deployer.restored_upgrade_inspector.RestoredDeploymentInspector._activation',return_value=self.activation))
        prefix='tools.service_deployer.upgrade_resources.'
        self.native=self.enterContext(patch(prefix+'verify_transition_application_state',side_effect=self.native_state))
        self.enterContext(patch(prefix+'_application_snapshot',return_value={'initialization_fingerprint':'d'*64}))
        self.enterContext(patch(prefix+'restored_application_provenance',return_value=self.context.origin))
        self.enterContext(patch(prefix+'pg_owned_and_quiescent'))
        self.enterContext(patch(prefix+'BackupJob',side_effect=self.backup_job))
        self.enterContext(patch(prefix+'UpgradeJob',side_effect=self.inspected_job))
        self.enterContext(patch(prefix+'LocalApplication',side_effect=self.application))
        self.enterContext(patch(prefix+'DeploymentContainerInventory',side_effect=self.inventory))
        self.enterContext(patch('tools.service_deployer.managed_application_upgrade.LocalApplication',side_effect=self.application))
        self.enterContext(patch('tools.service_deployer.managed_application_upgrade.UpgradeJob',side_effect=self.native_job))
        self.enterContext(patch.object(DockerService,'_validate_image'));self.enterContext(patch.object(DockerService,'_validate_network'))
        self.enterContext(patch.object(DockerService,'health',autospec=True,side_effect=lambda service,**kw:{
            'status':'ready','instance_id':service.instance_id,'release_digest':service.release.digest}))
        self.main.resolver.side_effect=self.resolve

    def resolve(self,execution):
        self.observer=self.Observer(execution,self.resumes,self.context,self.f.producer,self.f.registry)
        def verify(phase,**values):
            self.phase=phase;self.phases.append(phase)
            return self.observer.verify(phase,**values)
        return self.main.Slot(self.context.service,self.context.environments['runtime'],self.context.environments['migration'],
            verify,lambda original:self.f.producer.prepare(original,self.context,self.f.registry))

    def native_state(self,*args,side,quiescent):
        expected='after' if self.native_finished else 'before'
        self.assertEqual(side,expected)
        self.assertEqual(quiescent,self.phase in ('quiescent','before_native','after_native','before_start'))
        return SimpleNamespace(epoch=3 if side=='after' else 2)

    def backup_job(self,*args,**kwargs):
        job=self.f.jobs[0]
        if self.bad_backup:job.inspected.return_value['Id']='f'*64
        return job

    def receipt(self,transition):
        import hashlib
        return {'request_id':transition.request_id,'installation_id':transition.installation_id,
            'instance_id':transition.instance_id,'release_digest':transition.to_release,'epoch':transition.to_epoch,
            'fingerprint':hashlib.sha256(transition.document()).hexdigest(),'replayed':False}

    def inspected_job(self,service,transition):
        import hashlib
        job=Mock();job.name='siteos-cv-job-'+hashlib.sha256((transition.request_id+':transition_release').encode()).hexdigest()[:24]
        job.inspected.side_effect=lambda **kw:{'Id':'7'*64,'State':{'Status':'exited' if self.native_finished else 'created','Running':False}}
        value={'status':'completed','action':'apply','transition':self.receipt(transition)}
        job.receipt.side_effect=lambda received:received if received==value else (_ for _ in ()).throw(ValueError('native receipt changed'))
        job._run.return_value=SimpleNamespace(stdout=json.dumps({} if self.bad_native else value).encode())
        return job

    def native_job(self,service,transition):
        import hashlib
        job=Mock();job.name='siteos-cv-job-'+hashlib.sha256((transition.request_id+':transition_release').encode()).hexdigest()[:24]
        def run(environment,*,on_created):
            self.native_created=True;on_created('7'*64)
            self.native_finished=True;self.main.calls.append('native')
            receipt=self.receipt(transition)
            if self.bad_native:receipt['fingerprint']='f'*64
            return {'status':'completed','action':'apply','transition':receipt}
        job.run.side_effect=run
        return job

    def application(self,service):
        app=Mock();old=service.image==self.context.service.image
        def inspect(*args,**kwargs):
            if not old and not self.new_created:return None
            running=self.old_running if old else self.new_running
            return {'Id':self.f.original.container_id if old else '8'*64,
                'State':{'Status':'running' if running else ('exited' if old else 'created'),'Running':running}}
        app.inspect.side_effect=inspect
        def observe_stop(environment,identity):
            row=inspect(environment)
            if (not old or row['Id']!=identity or row['State']!={'Status':'exited','Running':False}):
                raise ValueError('synthetic original is not stopped')
            return {'container_id':identity,'stopped':True}
        app.observe_stop.side_effect=observe_stop
        def stop(environment,identity,*,check_current,before_stop):
            before_stop(identity);check_current();self.old_running=False;self.main.calls.append('stop')
            return {'container_id':identity,'stopped':True}
        app.stop_existing.side_effect=stop
        def start(environment,*,check_current,on_created):
            self.new_created=True;on_created('8'*64);check_current();self.new_running=True;self.main.calls.append('start')
            return {'container_id':'8'*64,'loopback_port':service.loopback_port,'health':{
                'status':'ready','instance_id':service.instance_id,'release_digest':service.release.digest}}
        app.start_new.side_effect=start
        return app

    def inventory(self,*args,**values):
        states={self.f.original.container_id:('running',True) if self.old_running else ('exited',False),
            self.context.database_id:('running',True),'6'*64:('exited',False),'9'*64:('exited',False),
            '7'*64:('exited',False) if self.native_finished else ('created',False),
            '8'*64:('running',True) if self.new_running else ('created',False)}
        rows=[SimpleNamespace(container_id=cid,status=states[cid][0],running=states[cid][1]) for cid in values['expected_ids']]
        if self.unknown_at==self.phase:rows.append(SimpleNamespace(container_id='f'*64,status='exited',running=False))
        inventory=Mock();inventory.observe.return_value=SimpleNamespace(containers=tuple(rows))
        return inventory

    def run_worker(self):
        self.queued=self.main.f.submit()
        return self.q.run_next()

    def test_full_normal_phase_chain_checks_stopped_old_app_and_original_backup_native_new_app(self):
        result=self.run_worker()
        self.assertEqual(result['status'],'succeeded')
        self.assertEqual(self.phases,['preflight','before_stop','quiescent','before_native','after_native','before_start','after_start'])
        self.assertEqual(self.main.calls,['stop','native','start'])
        self.assertFalse(self.old_running);self.assertTrue(self.new_running)
        self.assertEqual(self.f.ledger.summary()['active_operations'],0)

    def test_unknown_stopped_resource_after_old_stop_blocks_native_without_cleanup_or_reinstall(self):
        self.unknown_at='quiescent';result=self.run_worker()
        self.assertEqual(result['status'],'needs_recovery');self.assertEqual(self.main.calls,['stop'])
        self.assertFalse(self.native_created);self.assertFalse(self.new_created)
        self.assertEqual(self.q.versions.head(self.f.original.deployment_id),self.main.f.head)
        self.assertEqual(self.f.ledger.summary()['active_operations'],1)

    def test_native_receipt_disagreement_preserves_committed_stage_and_blocks_new_app(self):
        self.bad_native=True;result=self.run_worker()
        self.assertEqual(result['status'],'needs_recovery');self.assertEqual(self.main.calls,['stop','native'])
        self.assertFalse(self.new_created)
        self.assertEqual(self.q.versions.head(self.f.original.deployment_id),self.main.f.head)

    def test_backup_cid_substitution_never_stops_old_application(self):
        self.bad_backup=True;result=self.run_worker()
        self.assertEqual(result['status'],'needs_recovery');self.assertEqual(self.main.calls,[])
        self.assertTrue(self.old_running)

    def test_unknown_process_before_new_start_preserves_created_cid_and_does_not_publish(self):
        self.unknown_at='before_start';result=self.run_worker()
        self.assertEqual(result['status'],'needs_recovery');self.assertEqual(self.main.calls,['stop','native'])
        self.assertTrue(self.new_created);self.assertFalse(self.new_running)
        with self.q.store._write() as db:
            self.assertEqual(db.execute("SELECT container_id FROM application_upgrade_step WHERE request_id=? AND step='new_application'",[self.queued['id']]).fetchone()[0],'8'*64)

    def test_new_application_environment_hash_must_match_the_original_sealed_runtime(self):
        from tools.service_deployer.application_upgrades import UpgradeExecution
        original=UpgradeExecution.intent
        def inconsistent(execution,step,contract):
            if step=='new_application':contract={**contract,'environment_hash':'f'*64}
            return original(execution,step,contract)
        with patch.object(UpgradeExecution,'intent',inconsistent):result=self.run_worker()
        self.assertEqual(result['status'],'needs_recovery')
        self.assertTrue(self.new_created);self.assertFalse(self.new_running)
        self.assertEqual(self.q.versions.head(self.f.original.deployment_id),self.main.f.head)

    def test_private_factory_composes_the_actual_preparer_and_observer_without_web_paths(self):
        from tools.service_deployer import upgrade_resources as module
        from tools.service_deployer.upgrade_storage import UpgradeBackupStorage
        self.assertTrue(callable(getattr(module,'restored_upgrade_deployment',None)),
            'The normal engine must be assembled from private loader inputs, not only an injected test slot')
        storage=Mock(spec=UpgradeBackupStorage);storage.coordinator=self.q.coordinator
        storage.registry.return_value=self.f.registry;storage.observe.return_value=self.f.registry
        self.f.producer.storage=storage
        self.main.resolver.side_effect=lambda execution:module.restored_upgrade_deployment(execution,self.resumes,self.f.producer)
        original=self.Observer.verify
        def observed(observer,phase,**values):
            self.phase=phase
            return original(observer,phase,**values)
        with patch.object(module,'current_restored_components',return_value=self.context),patch.object(self.Observer,'verify',observed):
            result=self.run_worker()
        self.assertEqual(result['status'],'succeeded')
        storage.observe.assert_called_once();storage.registry.assert_called_once()
        self.assertEqual(self.main.calls,['stop','native','start'])

    def test_fixed_jobs_with_logging_disabled_do_not_require_docker_logs(self):
        normal=self.inspected_job
        def no_logs(service,transition):
            job=normal(service,transition)
            job._run.side_effect=AssertionError('Product fixed jobs use --log-driver none; stdout was already authenticated by Root')
            return job
        with patch('tools.service_deployer.upgrade_resources.UpgradeJob',side_effect=no_logs):result=self.run_worker()
        self.assertEqual(result['status'],'succeeded')
