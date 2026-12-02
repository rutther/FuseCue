"""Published compensation resources: real Root/archive, mocked Docker/PG."""
from dataclasses import replace
import base64,hashlib,importlib.util,json,sqlite3,unittest,uuid
from types import SimpleNamespace
from unittest.mock import Mock,patch

import test_upgrade_compensation_publication as fixture
from tools.service_deployer.application_versions import ApplicationVersion
from tools.service_deployer.managed_application_upgrade import ManagedApplicationUpgrade
from tools.service_deployer.secrets_store import DeploymentSecrets


class RetainedCompensationTests(unittest.TestCase):
    def setUp(self):
        self.prepare_fixture()

    def prepare_fixture(self,kind='normal'):
        self.assertIsNotNone(importlib.util.find_spec('tools.service_deployer.retained_compensations'))
        from tools.service_deployer.retained_upgrades import inspect_retained_upgrades,retained_resource_ids
        self.inspect,self.ids=inspect_retained_upgrades,retained_resource_ids
        self.f=fixture.CompensationPublicationTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.child=self.f.using_attempt_fixture() if kind in ('query','attempt','attempt_discovered','attempt_discovered_retry','native_discovered','native_discovered_retry') else None
        self.q=self.f.q;self.n=self.f.f.n;self.p=self.n.f.p
        with self.q.coordinator.exclusive_operation() as permit:
            if kind in ('native_discovered','native_discovered_retry'):
                from tools.service_deployer.compensation_native_discovery import CompensationNativeDiscovery
                old=self.n.f.claim(permit);observe=old.observe
                def lost(name,cid):
                    if name=='database':raise OSError('synthetic original reverse creation response lost')
                    return observe(name,cid)
                with patch.object(old,'observe',side_effect=lost):
                    with self.assertRaises(OSError):self.n.driver.apply(old)
                e=self.n.regrant(old,permit)
                if kind=='native_discovered_retry':self.n.status='exited'
                with patch('tools.service_deployer.compensation_native_discovery.require_root'),\
                        patch('tools.service_deployer.compensation_native_discovery.find_native',return_value='b'*64):
                    CompensationNativeDiscovery(self.n.driver).confirm(e,confirmation='CONFIRM DISCOVERED REVERSE NATIVE')
                if kind=='native_discovered_retry':
                    self.assertEqual(self.child.f.engine.run(e).outcome,'not_committed')
                    e=self.n.regrant(e,permit);self.child.retry(e)
                else:self.n.driver.apply(e)
            elif kind=='query':
                e=self.child.f.failed_reverse(permit);self.child.f.engine.run(e)
            elif kind=='attempt':
                e=self.child.prepare(permit);self.child.retry(e)
            elif kind in ('attempt_discovered','attempt_discovered_retry'):
                from tools.service_deployer.compensation_attempt_discovery import CompensationAttemptDiscovery
                old=self.child.prepare(permit)
                with patch.object(self.child.driver.records,'observe',side_effect=OSError('synthetic write-attempt creation reply lost')):
                    with self.assertRaises(OSError):self.child.retry(old)
                e=self.child.n.regrant(old,permit)
                identity=old.row['id'];candidate=self.child.states[identity]['Id']
                if kind=='attempt_discovered_retry':self.child.states[identity]['State'].update(Status='exited',Running=False)
                with patch('tools.service_deployer.compensation_attempt_discovery.require_root'),\
                        patch('tools.service_deployer.compensation_attempt_discovery.find_attempt',return_value=candidate):
                    CompensationAttemptDiscovery(self.child.driver).confirm(e,identity,confirmation='CONFIRM DISCOVERED NATIVE ATTEMPT')
                if kind=='attempt_discovered_retry':
                    self.assertEqual(self.child.f.engine.run(e).outcome,'not_committed')
                    e=self.child.n.regrant(e,permit)
                self.child.retry(e)
            elif kind=='discovered':
                from tools.service_deployer.compensation_application_discovery import CompensationApplicationDiscovery
                old=self.f.prepare(permit,application=False)
                with patch.object(old,'observe',side_effect=OSError('synthetic application creation reply lost')):
                    with self.assertRaises(OSError):self.f.f.start(old)
                e=self.f.f.n.regrant(old,permit)
                with patch('tools.service_deployer.compensation_application_discovery.require_root'),\
                        patch('tools.service_deployer.compensation_application_discovery.find_application',return_value='c'*64):
                    CompensationApplicationDiscovery(self.f.f.driver).confirm(e,confirmation='CONFIRM DISCOVERED COMPENSATION APPLICATION')
                self.f.f.start(e)
            else:e=self.f.prepare(permit)
            self.operation=e.row['operation_id']
            if kind in ('query','attempt','attempt_discovered','attempt_discovered_retry','native_discovered','native_discovered_retry'):self.f.f.operation=self.operation;self.f.f.start(e)
            self.f.publish(e)
        self.native_starts=self.n.starts
        self.version=ApplicationVersion(**self.q.versions.head(self.n.f.deployment)['version'])
        old=self.p.context
        self.context=replace(old,version=self.version,service=ManagedApplicationUpgrade._service(old.service,
            *self.q.catalog._pair(self.version.release_digest),generation=self.version.generation_id))
        DeploymentSecrets(self.q.store,self.q.coordinator.key).get_or_create('restore-env:'+self.version.restore_id,lambda:old.environments)
        import tools.service_deployer.upgrade_resources as resources
        self.enterContext(patch('tools.service_deployer.retained_compensations.LocalApplication',side_effect=resources.LocalApplication))
        def job(service,transition,**kw):
            if kw.get('inspect'):return self.child.f.job(service,transition,**kw)
            if kw.get('attempt_id'):return self.child.job(service,transition,**kw)
            return self.n.job(service,transition) if transition.request_id==self.operation else self.p.inspected_job(service,transition)
        self.enterContext(patch('tools.service_deployer.retained_compensations.UpgradeJob',side_effect=job))
        self.enterContext(patch('tools.service_deployer.retained_upgrades.current_environments',return_value=old.environments))
        self.enterContext(patch('tools.service_deployer.retained_compensations.current_environments',return_value=old.environments))
        self.enterContext(patch('tools.service_deployer.retained_upgrades.BackupJob',side_effect=self.p.backup_job))
        self.before=self.q._record(self.n.f.failed['id']);self.calls=list(self.p.main.calls)

    def observe(self):
        with self.q.coordinator.exclusive_operation() as permit:
            return self.inspect(self.q.coordinator,self.q.catalog,self.context,permit=permit)

    def preserved(self):
        self.assertEqual(self.q._record(self.n.f.failed['id']),self.before)
        self.assertEqual(self.p.main.calls,self.calls)
        self.assertEqual((self.f.f.starts,self.f.f.creates,self.n.starts),(1,1,self.native_starts))

    def test_published_compensation_keeps_original_failed_resources_and_exact_metadata_ids(self):
        result=self.observe();expected={self.p.context.version.container_id,'9'*64,'7'*64,'8'*64,'b'*64}
        self.assertEqual(set(result.states),expected)
        self.assertTrue(all(v==('exited',False) for v in result.states.values()))
        self.assertEqual(set(self.ids(self.q.coordinator,self.version)),expected)
        self.assertNotIn(self.version.container_id,result.states)
        self.assertEqual(self.q.coordinator.capacity.summary()['active_operations'],3)
        self.preserved()

    def test_retained_query_is_verified_after_a_missing_original_reply(self):
        self.doCleanups();self.prepare_fixture('query')
        expected={self.p.context.version.container_id,'9'*64,'7'*64,'8'*64,'b'*64,
            *(state['Id'] for state in self.child.f.states.values())}
        result=self.observe()
        self.assertEqual(set(result.states),expected)
        self.assertEqual(set(self.ids(self.readonly_source(),self.version)),expected)
        self.assertEqual((self.child.f.query_creates,self.child.f.query_starts),(1,1))
        self.preserved()

    def test_retained_retry_keeps_both_query_and_attempt_without_reexecution(self):
        self.doCleanups();self.prepare_fixture('attempt')
        expected={self.p.context.version.container_id,'9'*64,'7'*64,'8'*64,'b'*64,
            *(state['Id'] for state in self.child.f.states.values()),
            *(state['Id'] for state in self.child.states.values())}
        result=self.observe()
        self.assertEqual(set(result.states),expected)
        self.assertEqual(set(self.ids(self.readonly_source(),self.version)),expected)
        self.assertEqual((self.child.creates,self.child.starts),(1,1))
        self.assertEqual((self.child.f.query_creates,self.child.f.query_starts),(1,1))
        identity=next(iter(self.child.states))
        self.child.states[identity]['State'].update(Status='running',Running=True)
        with self.assertRaises(ValueError):self.observe()
        self.preserved()

    def test_published_result_can_be_read_without_constructing_an_active_execution_or_control_queue(self):
        with patch('tools.service_deployer.upgrade_compensation_state.CompensationOperations.__init__',side_effect=AssertionError('no queue setup')):
            self.assertEqual(len(self.ids(self.q.coordinator,self.version)),5)
            self.assertEqual(len(self.observe().states),5)
        self.preserved()

    def test_partial_budget_finalization_is_accepted_but_foreign_ownership_is_rejected(self):
        with self.q.store._write() as db:
            doc=json.loads(db.execute('SELECT document FROM upgrade_compensation_publication WHERE operation_id=?',[self.operation]).fetchone()[0])
        ledger=self.q.coordinator.capacity;identity=next(r['claim']['operation_id'] for r in doc['capacity'] if r['kind']=='reverse')
        with ledger._write() as db:db.execute("UPDATE capacity_claim SET state='finished',cursor=4 WHERE operation_id=?",[identity])
        self.assertEqual(len(self.observe().states),5)
        with ledger._write() as db:db.execute('UPDATE capacity_claim SET token_hash=? WHERE operation_id=?',['f'*64,identity])
        with self.assertRaises(ValueError):self.observe()
        self.preserved()

    def test_restarted_failed_target_is_not_accepted_as_retained_history(self):
        self.n.f.target_state='running'
        with self.assertRaises(ValueError):self.observe()
        self.preserved()

    def test_replaced_archive_or_late_root_metadata_change_invalidates_observation(self):
        result=self.observe();archive=self.p.f.jobs[0].data/self.p.f.native_id/'backup.scb'
        body=archive.read_bytes();archive.write_bytes(body[:-1]+bytes([body[-1]^1]))
        with self.q.coordinator.exclusive_operation() as permit,self.assertRaises(ValueError):result.check(permit=permit)
        archive.write_bytes(body)
        with self.q.store._write() as db:db.execute("UPDATE upgrade_compensation_operation SET state='needs_recovery' WHERE id=?",[self.operation])
        with self.assertRaises(ValueError):self.observe()
        self.preserved()

    def test_missing_compensation_publication_does_not_fall_back_to_normal_upgrade_history(self):
        with self.q.store._write() as db:db.execute('DELETE FROM upgrade_compensation_publication WHERE operation_id=?',[self.operation])
        with self.assertRaises(ValueError):self.ids(self.q.coordinator,self.version)
        with self.assertRaises(ValueError):self.observe()
        self.preserved()

    def readonly_source(self):
        from tools.service_deployer.control_readonly import ReadOnlyControlStore
        from tools.service_deployer.coordinator import InstallCoordinator
        source=self.q.coordinator
        return InstallCoordinator(ReadOnlyControlStore(source.store.root),source.storage,{},source.key,
            lambda *a: (_ for _ in ()).throw(AssertionError('read only')),capacity=source.capacity)

    def test_compensation_ids_are_readable_from_an_actual_readonly_control_store(self):
        source=self.readonly_source()
        with source.store._write() as db:
            before=db.execute('PRAGMA schema_version').fetchone()[0]
        self.assertEqual(set(self.ids(source,self.version)),set(self.observe().states))
        with source.store._write() as db:
            self.assertEqual(db.execute('PRAGMA schema_version').fetchone()[0],before)
            with self.assertRaises(sqlite3.OperationalError):db.execute('CREATE TABLE forbidden(value)')
        self.preserved()

    def test_stable_current_inspector_includes_all_eight_compensation_resources(self):
        from tools.service_deployer.restored_upgrade_inspector import RestoredDeploymentInspector
        import tools.service_deployer.upgrade_resources as resources
        inspector=RestoredDeploymentInspector(self.p.resumes,self.q.catalog)
        self.p.resumes.restores.adapter=SimpleNamespace(targets=SimpleNamespace(verify_owned=lambda *a,reattachment=None:None))
        prefix='tools.service_deployer.restored_upgrade_inspector.'
        with patch(prefix+'current_restored_components',return_value=self.context),\
                patch(prefix+'LocalApplication',side_effect=resources.LocalApplication),\
                patch(prefix+'verify_current_application_state'),\
                patch(prefix+'_application_snapshot',return_value={'initialization_fingerprint':'d'*64}),\
                patch(prefix+'restored_application_provenance',return_value=self.context.origin),\
                patch(prefix+'DeploymentContainerInventory',side_effect=resources.DeploymentContainerInventory):
            with self.q.coordinator.exclusive_operation() as permit:
                result=inspector.inspect(self.version,permit=permit)
        self.assertEqual(len(result.inventory.containers),8)
        self.assertFalse(result.execution_ready)
        self.preserved()

    def test_original_snapshot_remains_a_restore_source_after_compensation_publication(self):
        from tools.service_deployer.coordinator import InstallCoordinator
        from tools.service_deployer.state import InstallStore
        from tools.service_deployer.storage import StorageRegistry
        from tools.service_deployer.upgrade_restore_sources import UpgradeRestoreSources
        root=self.q.store.root/'independent-restore-control'
        release=self.q.catalog._pair(self.p.context.version.release_digest)[0]
        target=InstallCoordinator(InstallStore(root),StorageRegistry('independent-restore',{'data':root}),
            {release.digest:release},base64.urlsafe_b64encode(b't'*32),
            lambda *a: (_ for _ in ()).throw(AssertionError('no source runtime')))
        sources=UpgradeRestoreSources(target,self.readonly_source(),self.version.deployment_id,max_bytes=16*1024**2)
        document=sources.resolve(self.before['id'])
        self.assertEqual(document['snapshot']['native_epoch'],self.p.context.version.pg_epoch)
        self.assertNotEqual(document['snapshot']['native_epoch'],self.version.pg_epoch)
        self.assertEqual(document['source_backup_id'],self.before['id'])
        self.assertEqual(sources.recovery_key(document),b'k'*32)
        self.assertTrue(sources.verify(document).is_file())
        with target.store._write() as db:sources.check_admission(db,document)
        self.assertEqual(sources.reference()['source_deployment_id'],self.version.deployment_id)
        with self.q.store._write() as db:
            db.execute('DELETE FROM upgrade_compensation_publication WHERE operation_id=?',[self.operation])
        with self.assertRaises(ValueError):sources.verify(document)
        with target.store._write() as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='restore_request'").fetchone())
        self.preserved()

    def test_next_upgrade_resource_preflight_keeps_the_compensation_history(self):
        from tools.service_deployer.application_upgrades import UpgradeExecution
        from tools.service_deployer.upgrade_resources import UpgradePhaseResources
        from tools.service_deployer.upgrade_catalog import parse_approval
        from tools.service_deployer.upgrade_contract import ReleaseTransition
        original_approval=parse_approval(self.before['approval_doc'])
        approval=self.q.catalog.approve(self.version.release_digest,self.version.image_id,
            original_approval.to_release,mode='upgrade')
        identity=str(uuid.uuid4())
        transition=ReleaseTransition(identity,self.version.installation_id,self.version.business_instance_id,
            approval.from_release,approval.to_release,self.version.pg_epoch,self.version.pg_epoch+1,
            approval.schema_hash,hashlib.sha256(approval.document()).hexdigest(),'upgrade',None)
        execution=Mock(spec=UpgradeExecution,queue=self.q,original=self.version,approval=approval,transition=transition)
        execution.row={'id':identity,'expected_head':self.q.versions.head(self.version.deployment_id)['fingerprint'],'root_epoch':None}
        self.p.phase='preflight'
        with self.q.coordinator.exclusive_operation() as permit:
            execution.permit=permit
            observer=UpgradePhaseResources(execution,self.p.resumes,self.context,self.p.f.producer,self.p.f.registry)
            with patch.object(observer,'_steps',return_value={}),patch.object(observer,'_native'),\
                    patch.object(self.q,'_record',return_value=execution.row):
                result=observer.verify('preflight',application_id=self.version.container_id,
                    release_digest=self.version.release_digest,pg_epoch=self.version.pg_epoch)
        self.assertEqual(result.resources,8)
        self.preserved()
