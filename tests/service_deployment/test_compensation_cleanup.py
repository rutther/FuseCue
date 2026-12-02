"""Published compensation cleanup: real Root/ledger/archive, mocked Docker/PG."""
import importlib.util,json,sqlite3,unittest,uuid
from types import SimpleNamespace
from unittest.mock import patch

import test_retained_compensations as fixture
from tools.service_deployer.state import InstallConflict


class CompensationCleanupTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('tools.service_deployer.compensation_cleanup'))
        self.f=fixture.RetainedCompensationTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.q=self.f.q;self.cleanup=self.q.compensation_cleanup;self.operation=self.f.operation
        with self.q.store._write() as db:
            plan=self.q.compensations._plan(db,self.operation)
            self.actor=plan['input']['actor_hash'];self.session=plan['input']['session_hash']
            self.before_publication=dict(db.execute('SELECT * FROM upgrade_compensation_publication WHERE operation_id=?',[self.operation]).fetchone())
        self.before_head=self.q.versions.head(self.f.version.deployment_id)
        from tools.service_deployer.restored_upgrade_inspector import RestoredDeploymentInspector
        import tools.service_deployer.upgrade_resources as resources
        self.inspector=RestoredDeploymentInspector(self.f.p.resumes,self.q.catalog)
        self.f.p.resumes.restores.adapter=SimpleNamespace(targets=SimpleNamespace(verify_owned=lambda *a,reattachment=None:None))
        prefix='tools.service_deployer.restored_upgrade_inspector.'
        self.enterContext(patch(prefix+'current_restored_components',return_value=self.f.context))
        self.enterContext(patch(prefix+'LocalApplication',side_effect=resources.LocalApplication))
        self.enterContext(patch(prefix+'verify_current_application_state'))
        self.enterContext(patch(prefix+'_application_snapshot',return_value={'initialization_fingerprint':'d'*64}))
        self.enterContext(patch(prefix+'restored_application_provenance',return_value=self.f.context.origin))
        self.enterContext(patch(prefix+'DeploymentContainerInventory',side_effect=resources.DeploymentContainerInventory))

    def submit(self,key=None):
        epoch=self.cleanup.maintenance_epoch(self.operation,actor_digest=self.actor,session_digest=self.session)
        from tools.service_deployer.compensation_business_steps import CompensationBusinessRecords
        with self.q.store._write() as db:
            pub=self.cleanup.records.publication(db,self.operation)
            restore=not CompensationBusinessRecords(self.q).ready(db,pub)
        return self.cleanup.submit(key or str(uuid.uuid4()),self.operation,expected_epoch=epoch,
            actor_digest=self.actor,session_digest=self.session,confirmation=
                'RESTORE BUSINESS AND FINISH COMPENSATION' if restore else 'FINISH PUBLISHED COMPENSATION')

    def claim(self,permit):
        return self.cleanup.claim(self.submit()['id'],permit=permit)

    def next_upgrade(self):
        from tools.service_deployer.upgrade_catalog import parse_approval
        target=parse_approval(self.f.before['approval_doc']).to_release
        return self.q.submit(str(uuid.uuid4()),self.f.version.deployment_id,target,self.before_head['fingerprint'],
            actor_digest=self.actor,session_digest=self.session,confirmation='UPGRADE APPLICATION ONLY')

    def unchanged(self):
        self.assertEqual(self.q.versions.head(self.f.version.deployment_id),self.before_head)
        with self.q.store._write() as db:
            self.assertEqual(dict(db.execute('SELECT * FROM upgrade_compensation_publication WHERE operation_id=?',[self.operation]).fetchone()),self.before_publication)
        self.f.preserved()

    def test_cleanup_releases_only_published_manifest_and_next_real_upgrade_uses_new_cursor(self):
        with self.assertRaises(InstallConflict):self.next_upgrade()
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.claim(permit);result=self.cleanup.run(e,self.inspector)
            self.assertEqual(result['status'],'succeeded')
            with self.assertRaises(InstallConflict):e.check()
            self.assertEqual(self.cleanup.run(e,self.inspector),result)
        self.assertEqual(self.q.coordinator.capacity.summary()['active_operations'],0)
        self.assertEqual(len(self.f.observe().states),5)
        self.assertFalse(self.f.f.publisher.get(self.operation,actor_digest=self.actor,session_digest=self.session)['maintenance_pending'])
        queued=self.next_upgrade();self.assertEqual(queued['status'],'queued')
        row=self.q._record(queued['id'])
        self.assertEqual(json.loads(row['guard_doc'])['maintenance_epoch'],self.f.version.root_epoch+1)
        def stop_after_claim(execution):
            execution.begin()
            raise OSError('synthetic stop after next upgrade Root claim; no resources')
        with patch.object(self.q.backend,'execute',side_effect=stop_after_claim):
            claimed=self.q.run_next()
        self.assertEqual(claimed['status'],'needs_recovery')
        self.assertEqual(self.q._record(queued['id'])['root_epoch'],self.f.version.root_epoch+2)
        from tools.service_deployer.restored_upgrade_inspector import RestoredNoExecutionInspector
        self.q.no_execution_inspector=RestoredNoExecutionInspector(self.q,self.f.p.resumes)
        ended=self.q.no_execution.finish(str(uuid.uuid4()),queued['id'],expected_epoch=claimed['epoch'],
            actor_digest=self.actor,session_digest=self.session,confirmation='FINISH UNEXECUTED UPGRADE')
        self.assertEqual(ended['status'],'not_executed')
        self.assertEqual(ended['guard']['maintenance_epoch'],self.f.version.root_epoch+3)
        self.assertEqual(self.next_upgrade()['status'],'queued')
        self.unchanged()

    def test_ledger_completion_reply_loss_requires_fresh_authority_and_does_not_replay_work(self):
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.claim(permit)
            with patch.object(self.cleanup,'_record_item',side_effect=OSError('synthetic Root audit interruption')):
                with self.assertRaises(OSError):self.cleanup.run(old,self.inspector)
            self.assertEqual(self.q.coordinator.capacity.summary()['active_operations'],2)
            with self.assertRaises(InstallConflict):old.check()
            new=self.claim(permit);self.assertGreater(new.row['root_epoch'],old.row['root_epoch'])
            result=self.cleanup.run(new,self.inspector)
        self.assertEqual(result['status'],'succeeded')
        self.assertEqual(self.q.coordinator.capacity.summary()['active_operations'],0)
        self.assertEqual(self.next_upgrade()['status'],'queued')
        self.unchanged()

    def test_revoked_current_actor_cannot_release_budget(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.claim(permit)
            with patch.object(self.q,'authorize',side_effect=InstallConflict('synthetic revoked actor')):
                with self.assertRaises(InstallConflict):self.cleanup.run(e,self.inspector)
            self.assertEqual(self.q.coordinator.capacity.summary()['active_operations'],3)
            with self.assertRaises(InstallConflict):e.check()
            self.assertEqual(self.cleanup.run(self.claim(permit),self.inspector)['status'],'succeeded')
        self.unchanged()

    def test_controller_restart_fences_running_cleanup_and_preserves_published_material(self):
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.claim(permit)
            self.assertEqual(self.q.interrupt_running(),1)
            with self.assertRaises(InstallConflict):old.check()
            self.assertEqual(self.cleanup.run(self.claim(permit),self.inspector)['status'],'succeeded')
        self.unchanged()

    def test_valid_mac_with_wrong_completion_epoch_does_not_unlock_another_upgrade(self):
        with self.q.coordinator.exclusive_operation() as permit:
            self.cleanup.run(self.claim(permit),self.inspector)
        with self.q.store._write() as db:
            row=db.execute('SELECT * FROM upgrade_compensation_cleanup_completion WHERE operation_id=?',[self.operation]).fetchone()
            value=json.loads(row['document']);value['maintenance_epoch']+=3
            doc=json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False)
            db.execute('UPDATE upgrade_compensation_cleanup_completion SET document=?,authentication=? WHERE operation_id=?',
                [doc,self.cleanup.records.mac(b'completion',doc),self.operation])
        with self.assertRaises(InstallConflict):self.next_upgrade()
        self.unchanged()

    def test_wrong_execution_token_cannot_interrupt_the_real_cleanup_owner(self):
        from tools.service_deployer.compensation_cleanup import CleanupExecution
        with self.q.coordinator.exclusive_operation() as permit:
            real=self.claim(permit);wrong=CleanupExecution(self.cleanup,real.row,'not-the-owner',permit)
            with self.assertRaises(InstallConflict):self.cleanup.run(wrong,self.inspector)
            self.assertEqual(real.check()['status'],'running')
            self.assertEqual(self.cleanup.run(real,self.inspector)['status'],'succeeded')
        self.unchanged()

    def test_reopened_audited_claim_invalidates_retained_history(self):
        with self.q.coordinator.exclusive_operation() as permit:
            self.cleanup.run(self.claim(permit),self.inspector)
        ledger=self.q.coordinator.capacity
        with ledger._write() as db:
            claim=db.execute('SELECT operation_id FROM capacity_claim LIMIT 1').fetchone()[0]
            db.execute("UPDATE capacity_claim SET state='active',cursor=0 WHERE operation_id=?",[claim])
        with self.assertRaises(ValueError):self.f.observe()
        self.unchanged()

    def test_foreign_budget_is_not_released_with_the_published_manifest(self):
        ledger=self.q.coordinator.capacity
        with ledger._write() as db:
            row=dict(db.execute('SELECT * FROM capacity_claim LIMIT 1').fetchone());row['operation_id']=str(uuid.uuid4())
            db.execute('INSERT INTO capacity_claim('+','.join(row)+') VALUES('+','.join('?' for _ in row)+')',list(row.values()))
        with self.q.coordinator.exclusive_operation() as permit:
            self.assertEqual(self.cleanup.run(self.claim(permit),self.inspector)['status'],'succeeded')
        self.assertEqual(ledger.summary()['active_operations'],1)
        self.unchanged()

    def test_revocation_after_ledger_finish_leaves_no_false_root_audit_and_can_be_resumed(self):
        ledger=self.q.coordinator.capacity;original=ledger.complete_verified;authorize=self.q.authorize;revoked=[False]
        def finish(*args,**kw):
            result=original(*args,**kw);revoked[0]=True;return result
        def auth(*args,**kw):
            if revoked[0]:raise InstallConflict('synthetic revoke after ledger completion')
            return authorize(*args,**kw)
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.claim(permit)
            with patch.object(ledger,'complete_verified',side_effect=finish),patch.object(self.q,'authorize',side_effect=auth):
                with self.assertRaises(InstallConflict):self.cleanup.run(e,self.inspector)
            with self.q.store._write() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM upgrade_compensation_cleanup_item').fetchone()[0],0)
            self.assertEqual(ledger.summary()['active_operations'],2)
            self.assertEqual(self.cleanup.run(self.claim(permit),self.inspector)['status'],'succeeded')
        self.unchanged()

    def test_revocation_before_host_commit_keeps_all_original_claims(self):
        ledger=self.q.coordinator.capacity;release=ledger.complete_verified;authorize=self.q.authorize;revoked=[]
        before=ledger.summary()['active_operations']
        def boundary(*args,**kw):
            revoked.append(True);return release(*args,**kw)
        def auth(*args,**kw):
            if revoked:raise InstallConflict('revoked at compensation cleanup commit')
            return authorize(*args,**kw)
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.claim(permit)
            with patch.object(ledger,'complete_verified',side_effect=boundary),patch.object(self.q,'authorize',side_effect=auth):
                with self.assertRaises(InstallConflict):self.cleanup.run(e,self.inspector)
            self.assertEqual(ledger.summary()['active_operations'],before)
            with self.q.store._write() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM upgrade_compensation_cleanup_item').fetchone()[0],0)
        self.unchanged()

    def test_cleanup_scope_removed_at_host_commit_keeps_all_claims(self):
        ledger=self.q.coordinator.capacity;release=ledger.complete_verified;revoked=[]
        def boundary(*args,**kw):
            revoked.append(True);return release(*args,**kw)
        def intent(*args,**kw):
            if revoked:raise PermissionError('cleanup scope removed at commit')
        before=ledger.summary()['active_operations']
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.claim(permit)
            with patch.object(self.q,'authority',SimpleNamespace(require_intent=intent)):
                with patch.object(ledger,'complete_verified',side_effect=boundary):
                    with self.assertRaises(PermissionError):self.cleanup.run(e,self.inspector)
            self.assertEqual(ledger.summary()['active_operations'],before)
        self.unchanged()

    def test_finished_reply_loss_reads_original_result_without_releasing_again(self):
        ledger=self.q.coordinator.capacity
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.claim(permit)
            with patch.object(self.cleanup,'get',side_effect=OSError('synthetic final reply loss')):
                with self.assertRaises(OSError):self.cleanup.run(e,self.inspector)
            with patch.object(ledger,'complete_verified',side_effect=AssertionError('must not release again')):
                self.assertEqual(self.cleanup.run(e,self.inspector)['status'],'succeeded')
        self.assertEqual(self.next_upgrade()['status'],'queued')
        self.unchanged()

    def test_queued_expiry_is_idempotent_and_catalog_pending_matches_authenticated_completion(self):
        import tools.service_deployer.compensation_cleanup as module
        key=str(uuid.uuid4());first=self.submit(key);self.assertEqual(self.submit(key),first)
        catalog=lambda:self.q.catalog_for(self.f.version.deployment_id,actor_digest=self.actor,session_digest=self.session)
        self.assertTrue(catalog()['maintenance_pending'])
        self.assertFalse(catalog()['supported'])
        with self.q.store._write() as db:created=self.cleanup.records.request(db,first['id'])['input']['created_at']
        with self.q.coordinator.exclusive_operation() as permit:
            with patch.object(module.time,'time',return_value=created+module.ADMISSION+1):
                with self.assertRaises(InstallConflict):self.cleanup.claim(first['id'],permit=permit)
            self.assertEqual(self.cleanup.get(first['id'],actor_digest=self.actor,session_digest=self.session)['status'],'expired')
            self.assertEqual(self.q.coordinator.capacity.summary()['active_operations'],3)
            self.assertEqual(self.cleanup.run(self.claim(permit),self.inspector)['status'],'succeeded')
        self.assertFalse(catalog()['maintenance_pending'])
        self.assertTrue(catalog()['supported'])
        self.unchanged()

    def test_existing_legacy_index_migrates_without_rewriting_failed_requests(self):
        from tools.service_deployer.application_upgrades import ApplicationUpgradeRequests
        with self.q.store._write() as db:
            db.execute("CREATE UNIQUE INDEX one_active_application_upgrade ON application_upgrade_request(deployment_id) WHERE status IN ('queued','running','needs_recovery')")
        fresh=ApplicationUpgradeRequests(self.q.coordinator,self.q.catalog,authorize=self.q.authorize,backend=self.q.backend)
        with self.q.store._write() as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='one_active_application_upgrade'").fetchone())
            self.assertIsNotNone(db.execute("SELECT name FROM sqlite_master WHERE name='one_active_application_upgrade_per_head'").fetchone())
        with self.q.coordinator.exclusive_operation() as permit:self.cleanup.run(self.claim(permit),self.inspector)
        old=self.q;self.q=fresh
        try:self.assertEqual(self.next_upgrade()['status'],'queued')
        finally:self.q=old
        # This is an explicit control-schema compatibility boundary. An old
        # controller cannot recreate its former index after both heads coexist.
        with self.q.store._write() as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("CREATE UNIQUE INDEX one_active_application_upgrade ON application_upgrade_request(deployment_id) WHERE status IN ('queued','running','needs_recovery')")
        self.unchanged()
