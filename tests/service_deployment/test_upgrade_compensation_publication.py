"""Root atomic compensation publication; real journals, mocked native/IO."""
import importlib.util,json,unittest,uuid
from unittest.mock import patch

import test_upgrade_compensation_application as fixture
from tools.service_deployer.capacity import CapacityError
from tools.service_deployer.state import InstallConflict


class CompensationPublicationTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('tools.service_deployer.upgrade_compensation_publication'))
        from tools.service_deployer.upgrade_compensation_publication import CompensationPublisher
        self.f=fixture.CompensationApplicationTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.q=self.f.q;self.ops=self.q.compensations
        self.enterContext(patch('tools.service_deployer.upgrade_compensation_publication.require_root'))
        self.publisher=CompensationPublisher(self.f.driver)

    def prepare(self,permit,*,application=True):
        e=self.f.prepare(permit)
        if application:self.f.start(e)
        return e

    def get(self,e):return self.publisher.get(e.row['operation_id'],actor_digest=e.row['input']['actor_hash'],session_digest=e.row['input']['session_hash'])

    def publish(self,e):return self.publisher.publish(e)

    def unchanged(self):self.f.preserved()

    def test_publishes_only_final_compensated_generation_and_fences_old_execution_without_marking_failed_target_successful(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.prepare(permit);result=self.publish(e)
            head=self.q.versions.head(self.f.n.f.deployment)
            self.assertEqual((head['version']['sequence'],head['version']['pg_epoch']),(1,3))
            self.assertEqual((head['version']['container_id'],head['version']['generation_id']),('c'*64,e.row['operation_id']))
            self.assertEqual(head['version']['image_id'],self.f.n.f.head['version']['image_id'])
            self.assertEqual(result['head_fingerprint'],head['fingerprint']);self.assertTrue(result['maintenance_pending'])
            self.assertEqual((result['state'],result['is_current']),('published',True))
            self.assertEqual(self.ops.get(e.row['operation_id'],actor_digest=e.row['input']['actor_hash'],
                session_digest=e.row['input']['session_hash'])['state'],'published')
            with self.assertRaises(InstallConflict):e.check()
            self.assertEqual(self.publish(e),result);self.assertEqual(self.get(e),result)
            self.assertEqual(self.ops.interrupt_running(),0)
            self.assertEqual(self.q._record(self.f.n.f.failed['id']),self.f.n.f.parent)
            self.assertEqual((self.f.starts,self.f.creates,self.f.n.starts),(1,1,1))
            self.assertEqual(self.f.n.f.p.f.ledger.summary()['active_operations'],3)
            with self.q.store._write() as db:
                grant=self.ops._grant(db,e.row['id']);plan=self.ops._plan(db,e.row['operation_id'])
                root=db.execute('SELECT state,phase,token_hash FROM maintenance_operation WHERE id=?',
                    [head['version']['restore_id'] or self.f.n.f.failed['id']]).fetchone()
            self.assertEqual((grant['status'],grant['token_hash'],plan['state']),('succeeded',None,'published'))
            self.assertEqual(root[1: ],('compensation_cleanup_pending',None))

    def test_head_write_failure_rolls_back_publication_grant_and_maintenance_in_the_same_transaction(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.prepare(permit)
            with self.q.store._write() as db:
                db.execute("CREATE TRIGGER reject_compensation_head BEFORE UPDATE ON application_version_head BEGIN SELECT RAISE(ABORT,'synthetic head failure'); END")
            with self.assertRaises(ValueError):self.publish(e)
            self.assertIsNotNone(e.check())
            with self.q.store._write() as db:self.assertEqual(db.execute('SELECT count(*) FROM upgrade_compensation_publication').fetchone()[0],0)
        self.unchanged()

    def test_committed_publication_reply_loss_reads_original_result_without_another_transition_or_start(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.prepare(permit);append=self.q.versions.append_compensated
            def lost(*args,**values):append(*args,**values);raise OSError('synthetic publication reply lost')
            with patch.object(self.q.versions,'append_compensated',side_effect=lost):
                with self.assertRaises(OSError):self.publish(e)
            result=self.get(e);self.assertEqual(self.publish(e),result)
            self.assertEqual((self.f.starts,self.f.creates,self.f.n.starts),(1,1,1))
            with self.assertRaises(InstallConflict):e.check()
            self.assertEqual(len(self.q.versions.history(self.f.n.f.deployment)),2)

    def test_current_authority_is_rechecked_inside_the_publication_transaction(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.prepare(permit);append=self.q.versions.append_compensated
            def revoked(*args,**values):
                with patch.object(self.q,'authorize',side_effect=PermissionError('synthetic revoked user')):
                    return append(*args,**values)
            with patch.object(self.q.versions,'append_compensated',side_effect=revoked):
                with self.assertRaises(PermissionError):self.publish(e)
            self.assertIsNotNone(e.check())
        self.unchanged()

    def test_missing_application_completion_or_unknown_resources_cannot_publish(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.prepare(permit,application=False)
            with self.assertRaises(ValueError):self.publish(e)
            self.f.start(e);self.f.n.f.foreign=True
            with self.assertRaises(ValueError):self.publish(e)
            self.f.n.f.foreign=False
        self.unchanged()

    def test_finished_physical_work_can_publish_metadata_when_future_peak_space_is_unavailable(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.prepare(permit)
            with patch.object(self.f.n.f.p.f.ledger,'_space',side_effect=CapacityError('synthetic no future write space')):
                result=self.publish(e)
            self.assertEqual(result['state'],'published');self.assertTrue(result['maintenance_pending'])
            self.assertEqual(self.f.n.f.p.f.ledger.summary()['active_operations'],3)

    def test_re_signed_but_different_publication_version_is_not_a_valid_readback(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.prepare(permit);self.publish(e)
            with self.q.store._write() as db:
                row=db.execute('SELECT * FROM upgrade_compensation_publication WHERE operation_id=?',[e.row['operation_id']]).fetchone()
                value=json.loads(row['document']);value['version']['container_id']='f'*64
                doc=json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False)
                db.execute('UPDATE upgrade_compensation_publication SET document=?,authentication=? WHERE operation_id=?',
                    [doc,self.publisher.records.mac(doc),e.row['operation_id']])
            with self.assertRaises(ValueError):self.get(e)

    def test_historical_result_readback_still_requires_current_user_authority(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.prepare(permit);self.publish(e)
            with patch.object(self.q,'authorize',side_effect=PermissionError('synthetic revoked reader')):
                with self.assertRaises(PermissionError):self.get(e)
                with self.assertRaises(PermissionError):self.publish(e)
            self.assertEqual((self.f.starts,self.f.creates,self.f.n.starts),(1,1,1))

    def test_re_signed_foreign_reverse_source_or_budget_kind_is_not_a_valid_publication(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.prepare(permit);self.publish(e)
            with self.q.store._write() as db:
                original=db.execute('SELECT document,authentication FROM upgrade_compensation_publication WHERE operation_id=?',[e.row['operation_id']]).fetchone()
            for target in ('source','budget'):
                value=json.loads(original['document'])
                if target=='source':value['reverse_source']['id']=str(uuid.uuid4())
                else:value['capacity'][0]['kind']='application'
                doc=json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False)
                with self.q.store._write() as db:
                    db.execute('UPDATE upgrade_compensation_publication SET document=?,authentication=? WHERE operation_id=?',
                        [doc,self.publisher.records.mac(doc),e.row['operation_id']])
                with self.subTest(target=target),self.assertRaises(ValueError):self.get(e)
            with self.q.store._write() as db:
                db.execute('UPDATE upgrade_compensation_publication SET document=?,authentication=? WHERE operation_id=?',
                    [*original,e.row['operation_id']])
            self.assertEqual(self.get(e)['state'],'published')

    def using_attempt_fixture(self):
        from tools.service_deployer.upgrade_compensation_publication import CompensationPublisher
        import test_upgrade_compensation_attempt as attempts
        self.doCleanups();a=attempts.CompensationAttemptTests();a.setUp();self.addCleanup(a.doCleanups)
        self.f=fixture.CompensationApplicationTests();self.f.prepare_fixture(native=a.n);self.addCleanup(self.f.doCleanups)
        self.q=a.q;self.ops=self.q.compensations
        self.enterContext(patch('tools.service_deployer.upgrade_compensation_publication.require_root'))
        self.publisher=CompensationPublisher(self.f.driver)
        return a

    def test_committed_query_receipt_can_publish_without_filling_original_missing_stdout(self):
        a=self.using_attempt_fixture()
        with self.q.coordinator.exclusive_operation() as permit:
            e=a.f.failed_reverse(permit);a.f.engine.run(e);self.f.operation=e.row['operation_id']
            self.f.start(e);self.publish(e)
            with self.q.store._write() as db:
                record=self.publisher.records.record(db,e.row['operation_id'])
                self.assertIsNone(self.ops._steps(db,self.ops._plan(db,e.row['operation_id']))['database']['result'])
            self.assertEqual(record['reverse_source']['kind'],'query')
            self.assertEqual((a.n.creates,a.n.starts),(1,1));self.assertEqual((self.f.creates,self.f.starts),(1,1))

    def test_new_attempt_result_can_publish_with_all_original_and_child_budget_references(self):
        a=self.using_attempt_fixture()
        with self.q.coordinator.exclusive_operation() as permit:
            e=a.prepare(permit);a.retry(e);self.f.operation=e.row['operation_id']
            self.f.start(e);self.publish(e)
            with self.q.store._write() as db:
                record=self.publisher.records.record(db,e.row['operation_id'])
                original=self.ops._steps(db,self.ops._plan(db,e.row['operation_id']))['database']
            self.assertEqual((original['container_id'],original['result']),('b'*64,None))
            self.assertEqual(record['reverse_source']['kind'],'attempt')
            self.assertEqual({item['kind'] for item in record['capacity']},{'original','reverse','application','query','attempt'})
            self.assertEqual((a.creates,a.starts),(1,1));self.assertEqual(self.f.n.f.p.f.ledger.summary()['active_operations'],3)

    def test_published_status_without_the_atomic_publication_proof_is_not_reported_as_success(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.prepare(permit)
            with self.q.store._write() as db:
                db.execute("UPDATE upgrade_compensation_operation SET state='published' WHERE id=?",[e.row['operation_id']])
            with self.assertRaises(ValueError):self.ops.get(e.row['operation_id'],
                actor_digest=e.row['input']['actor_hash'],session_digest=e.row['input']['session_hash'])

    def test_new_publisher_authority_preserves_the_actual_earlier_application_writer_and_capacity_owner(self):
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.prepare(permit);app=old.step('application');new=self.f.n.regrant(old,permit)
            result=self.publish(new)
            with self.q.store._write() as db:
                record=self.publisher.records.record(db,new.row['operation_id'])
                saved=self.ops._steps(db,self.ops._plan(db,new.row['operation_id']))['application']
            self.assertEqual(record['grant_id'],new.row['id'])
            self.assertEqual((saved['result_grant'],saved['result_auth']),(old.row['id'],app['result_auth']))
            held=next(item for item in record['capacity'] if item['kind']=='application')
            self.assertEqual(held['claim']['epoch'],old.row['root_epoch'])
            self.assertEqual(result['root_epoch'],new.row['root_epoch'])
            self.assertEqual((self.f.starts,self.f.creates,self.f.n.starts),(1,1,1))
            with self.assertRaises(InstallConflict):old.check()
