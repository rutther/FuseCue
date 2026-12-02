"""Real queue composition; Docker/native transports are separately verified."""
import hashlib
import importlib.util
import os
from pathlib import Path
import unittest
from unittest.mock import Mock,patch

import test_application_upgrade_requests as fixture
from tools.service_deployer.docker_service import DockerService


class ManagedApplicationUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('tools.service_deployer.managed_application_upgrade'),
            'The durable queue must compose existing fixed stop/native/start engines')
        from tools.service_deployer.managed_application_upgrade import ManagedApplicationUpgrade,UpgradeDeployment
        self.Backend,self.Slot=ManagedApplicationUpgrade,UpgradeDeployment
        self.f=fixture.ApplicationUpgradeRequestTests('test_worker_publishes_new_generation_and_terminal_state_atomically')
        self.f.setUp();self.addCleanup(self.f.doCleanups)
        root=self.f.v.store.root;media=root/'media';temporary=root/'temporary'
        media.mkdir(mode=0o700);temporary.mkdir(mode=0o700)
        if os.name=='posix' and os.geteuid()==0:os.chown(temporary,10001,10001)
        version=self.f.v.base;runtime=self.f.c.runtimes[version.release_digest]
        self.old=DockerService(release=self.f.c.before,instance_id=version.business_instance_id,
            deployment_id=version.deployment_id,owner_id='6'*64,image=runtime.image_id,control_root=root,
            network='siteos-conversations-'+hashlib.sha256(version.deployment_id.encode()).hexdigest()[:24],
            network_id=version.network_id,loopback_port=version.loopback_port,media_root=media,temporary_root=temporary,
            image_contract={'bundle_digest':runtime.bundle_digest,'recipe_digest':runtime.recipe_digest})
        self.old.health=Mock(return_value={'status':'ready','instance_id':version.business_instance_id,'release_digest':version.release_digest})
        common={'CONVERSATIONS_INSTANCE_ID':version.business_instance_id,'CONVERSATIONS_RELEASE_DIGEST':version.release_digest,
            'CONVERSATIONS_SECRET_KEY':'synthetic-private-environment-never-log-this'}
        self.runtime={**common,'CONVERSATIONS_DB_USER':'runtime'}
        self.migration={**common,'CONVERSATIONS_DB_USER':'migrator'}
        self.check=Mock();self.preparer=Mock(side_effect=self.prepare)
        self.resolver=Mock(return_value=self.Slot(self.old,self.runtime,self.migration,self.check,self.preparer))
        self.backend=self.Backend(self.f.c.catalog,self.resolver)
        self.f.queue.backend=self.backend;self.calls=[];self.jobs=[]
        self.prepare_capacity()

    def prepare(self,execution):
        self.f.backup(execution);self.calls.append('backup')

    def application(self,service):
        app=Mock()
        if service is self.old:
            app.inspect.return_value={'Id':self.f.v.base.container_id,'State':{'Running':True}}
            def stop(environment,identity,*,check_current,before_stop):
                before_stop(identity);check_current();self.calls.append('stop')
                return {'container_id':identity,'stopped':True}
            app.stop_existing.side_effect=stop
        else:
            def start(environment,*,check_current,on_created):
                self.assertEqual(environment['CONVERSATIONS_DB_USER'],'runtime')
                self.assertEqual(service.generation_id,self.queued['id'])
                self.assertNotEqual(service.name,self.old.name)
                on_created('8'*64);check_current();self.calls.append('start')
                return {'container_id':'8'*64,'loopback_port':service.loopback_port,'health':{
                    'status':'ready','instance_id':service.instance_id,'release_digest':service.release.digest}}
            app.start_new.side_effect=start
        return app

    def job(self,service,transition):
        self.assertEqual(service.image,self.f.c.runtimes[self.f.c.after.digest].image_id)
        job=Mock();job.name='siteos-cv-job-'+hashlib.sha256((transition.request_id+':transition_release').encode()).hexdigest()[:24]
        self.jobs.append(job)
        def run(environment,*,on_created):
            self.assertEqual(environment['CONVERSATIONS_DB_USER'],'migrator')
            self.assertNotIn('runtime',str(environment['CONVERSATIONS_DB_USER']))
            on_created('7'*64);self.calls.append('native')
            receipt={'request_id':transition.request_id,'installation_id':transition.installation_id,
                'instance_id':transition.instance_id,'release_digest':transition.to_release,'epoch':transition.to_epoch,
                'fingerprint':hashlib.sha256(transition.document()).hexdigest(),'replayed':False}
            return {'status':'completed','action':'apply','transition':receipt}
        job.run.side_effect=run
        return job

    def run_worker(self):
        with patch('tools.service_deployer.managed_application_upgrade.LocalApplication',side_effect=self.application),\
                patch('tools.service_deployer.managed_application_upgrade.UpgradeJob',side_effect=self.job),\
                patch.object(DockerService,'_validate_image'),patch.object(DockerService,'_validate_network'):
            return self.f.queue.run_next()

    def test_fixed_engines_stop_native_start_publish_in_order_with_private_environments(self):
        self.queued=self.f.submit();result=self.run_worker()
        self.assertEqual(result['status'],'succeeded');self.assertEqual(self.calls,['backup','stop','native','start'])
        self.assertEqual(self.f.v.versions.head(self.f.v.base.deployment_id)['version']['container_id'],'8'*64)
        self.assertNotIn('synthetic-private-environment',str(result))
        self.assertEqual([call.args[0] for call in self.check.call_args_list],
            ['preflight','before_stop','quiescent','before_native','after_native','before_start','after_start'])

    def test_shared_step_rejection_after_preparation_does_not_stop_or_publish(self):
        self.queued=self.f.submit()
        with patch('tools.service_deployer.upgrade_steps.advance',side_effect=ValueError('unverified step')) as advance:
            result=self.run_worker()
        self.assertEqual(result['status'],'needs_recovery')
        self.assertEqual(self.calls,['backup'])
        self.assertEqual(self.f.v.versions.head(self.f.v.base.deployment_id),self.f.head)
        self.assertEqual(advance.call_count,1)
        self.assertEqual(advance.call_args.kwargs['phase'],'before_stop')

    def test_readonly_preflight_failure_does_not_stop_the_original_application(self):
        self.queued=self.f.submit();self.check.side_effect=ValueError('resource changed')
        result=self.run_worker()
        self.assertEqual(result['status'],'failed');self.assertEqual(self.calls,[])
        self.assertEqual(self.f.v.versions.head(self.f.v.base.deployment_id),self.f.head)
        self.assert_no_upgrade_environment()

    def assert_no_upgrade_environment(self):
        with self.f.v.store._write() as db:
            exists=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deployment_secret'").fetchone()
            if exists:
                self.assertIsNone(db.execute('SELECT 1 FROM deployment_secret WHERE label=?',
                    ['application-upgrade-env:'+self.queued['id']]).fetchone(),
                    'Rejected preflight/preparation must not persist a candidate environment')

    def test_private_environment_is_saved_only_after_preparation_before_stop(self):
        from tools.service_deployer.secrets_store import DeploymentSecrets
        self.queued=self.f.submit()
        normal=self.preparer.side_effect
        def prepare(execution):
            self.assert_no_upgrade_environment()
            self.assertIsNotNone(execution.check()['root_epoch'])
            return normal(execution)
        self.preparer.side_effect=prepare
        def verify(phase,**kwargs):
            if phase=='preflight':self.assert_no_upgrade_environment()
            if phase=='before_stop':
                saved=DeploymentSecrets(self.f.v.store,self.f.v.coordinator.key).get(
                    'application-upgrade-env:'+self.queued['id'])
                self.assertEqual(saved['runtime']['CONVERSATIONS_DB_USER'],'runtime')
                self.assertEqual(saved['migration']['CONVERSATIONS_DB_USER'],'migrator')
                self.assertEqual(saved['runtime']['CONVERSATIONS_RELEASE_DIGEST'],self.f.c.after.digest)
        self.check.side_effect=verify
        self.assertEqual(self.run_worker()['status'],'succeeded')

    def test_interrupted_preparation_cannot_persist_environment_or_stop_application(self):
        self.queued=self.f.submit()
        normal=self.preparer.side_effect
        def interrupted(execution):
            prepared=normal(execution)
            self.assertEqual(self.f.queue.interrupt_running(),1)
            return prepared
        self.preparer.side_effect=interrupted
        result=self.run_worker()
        self.assertEqual(result['status'],'needs_recovery')
        self.assertEqual(self.calls,['backup'])
        self.assert_no_upgrade_environment()
        self.assertEqual(self.f.v.versions.head(self.f.v.base.deployment_id),self.f.head)

    def test_lost_native_reply_retains_original_job_and_old_head_without_starting_new_app(self):
        self.queued=self.f.submit();normal=self.job
        def lost(service,transition):
            job=normal(service,transition)
            def interrupted(environment,*,on_created):
                on_created('7'*64);raise OSError('lost native reply')
            job.run.side_effect=interrupted
            return job
        self.job=lost;result=self.run_worker()
        self.assertEqual(result['status'],'needs_recovery');self.assertEqual(self.calls,['backup','stop'])
        self.assertEqual(self.f.v.versions.head(self.f.v.base.deployment_id),self.f.head)
        with self.f.v.store._write() as db:
            self.assertEqual(db.execute("SELECT container_id FROM application_upgrade_step WHERE request_id=? AND step='database'",[self.queued['id']]).fetchone()[0],'7'*64)

    def test_backup_preparation_is_an_explicit_required_lifecycle_step(self):
        import inspect
        self.assertIn('prepare',inspect.signature(self.Slot).parameters,
            'Backup writes must follow the durable root claim and precede the old application stop')

    def prepare_capacity(self,*,omit_holder=False):
        from dataclasses import replace
        import uuid
        from tools.service_deployer.capacity import CapacityLedger
        from tools.service_deployer.storage import StorageRegistry
        from tools.service_deployer.upgrade_capacity import UpgradeCapacity
        from tools.service_deployer.upgrade_backup import PreparedUpgrade
        if not hasattr(self,'_capacity_preparation'):
            root=self.f.v.store.root;self.ledger=CapacityLedger(root/'prepared-ledger','owned-host',boot_id=str(uuid.uuid4()))
            self.f.v.coordinator.capacity=self.ledger
            roots={'control':root,'ledger':self.ledger.root,'temporary':self.old.temporary_root}
            for name in ('database','backup'):
                path=root/('prepared-'+name);path.mkdir(mode=0o700);roots[name]=path
            registry=StorageRegistry(self.f.v.base.deployment_id,roots)
            discover=StorageRegistry.discover
            self.enterContext(patch.object(StorageRegistry,'discover',lambda reg,key:replace(discover(reg,key),
                free_bytes=900*1024**2,available_inodes=1000000)))
            capacity=UpgradeCapacity(self.f.v.coordinator,{'max_backup_bytes':1024**2,'database_peak_bytes':1024**2,
                'temporary_peak_bytes':1024**2,'control_peak_bytes':1024**2,'basis':'Bounded synthetic adapter composition'})
            self._capacity_preparation=(capacity,registry)
        capacity,registry=self._capacity_preparation
        def prepared(execution):
            hold=capacity.reserve(execution,registry);self.prepare(execution)
            if omit_holder:return None
            with self.f.v.store._write() as db:proof=execution._step(db,'backup')['result']
            return PreparedUpgrade(proof,hold)
        self.preparer.side_effect=prepared

    def test_prepared_backup_and_hold_are_consumed_and_released_after_publication(self):
        self.prepare_capacity();self.queued=self.f.submit()
        result=self.run_worker();self.assertEqual(result['status'],'succeeded')
        self.assertFalse(result['maintenance_pending']);self.assertEqual(self.ledger.summary()['active_operations'],0)
        self.assertEqual(self.calls,['backup','stop','native','start'])

    def test_published_cleanup_failure_stays_successful_but_gates_another_upgrade(self):
        from tools.service_deployer.capacity import CapacityError
        self.prepare_capacity();self.queued=self.f.submit()
        with patch.object(self.ledger,'complete',side_effect=CapacityError('retained pending receipt')):result=self.run_worker()
        self.assertEqual(result['status'],'succeeded');self.assertTrue(result['maintenance_pending'])
        self.assertEqual(self.ledger.summary()['active_operations'],1)
        self.assertEqual(self.calls,['backup','stop','native','start'])

    def test_reserved_peak_without_prepared_holder_never_stops_old_app(self):
        self.prepare_capacity(omit_holder=True);self.queued=self.f.submit()
        self.assertEqual(self.run_worker()['status'],'needs_recovery')
        self.assertEqual(self.calls,['backup']);self.assertEqual(self.ledger.summary()['active_operations'],1)
        self.assert_no_upgrade_environment()

    def test_none_preparation_without_any_capacity_never_seals_candidate_environment(self):
        self.preparer.side_effect=None;self.preparer.return_value=None;self.queued=self.f.submit()
        self.assertEqual(self.run_worker()['status'],'needs_recovery')
        self.assert_no_upgrade_environment();self.assertEqual(self.calls,[])

    def test_unknown_backup_after_root_claim_blocks_stop_and_preserves_the_original_request(self):
        self.queued=self.f.submit();self.preparer.side_effect=OSError('backup reply lost')
        result=self.run_worker()
        self.assertEqual(result['status'],'needs_recovery');self.assertEqual(self.calls,[])
        self.assertEqual(self.f.v.versions.head(self.f.v.base.deployment_id),self.f.head)
        self.assertIsNone(self.f.queue.run_next())
        self.assert_no_upgrade_environment()
