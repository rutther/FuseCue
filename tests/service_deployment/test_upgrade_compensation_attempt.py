"""Proven-uncommitted retries keep original facts and use real fresh grants."""
import hashlib,importlib.util,json,unittest
from types import SimpleNamespace
from unittest.mock import Mock,patch

import test_upgrade_compensation_query as query_fixture
from tools.service_deployer.upgrade_job import UpgradeJob
from tools.service_deployer.state import InstallConflict
from tools.service_deployer.capacity import CapacityError


class CompensationAttemptTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('tools.service_deployer.upgrade_compensation_attempt'))
        from tools.service_deployer.upgrade_compensation_attempt import CompensationAttemptDriver
        self.f=query_fixture.CompensationQueryTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.n=self.f.n;self.q=self.f.q;self.states={};self.creates=0;self.starts=0;self.cut=None
        self.enterContext(patch('tools.service_deployer.upgrade_compensation_attempt.UpgradeJob',side_effect=self.job))
        self.enterContext(patch('tools.service_deployer.upgrade_compensation_attempt.require_root'))
        self.enterContext(patch('tools.service_deployer.upgrade_compensation_attempt._application_snapshot',
            return_value={'initialization_fingerprint':'d'*64}))
        self.enterContext(patch('tools.service_deployer.upgrade_compensation_attempt.verify_transition_application_state',
            side_effect=self.n.f.p.native))
        import tools.service_deployer.upgrade_resources as resources
        inventory=resources.DeploymentContainerInventory
        def all_resources(*args,**values):
            ids={v['Id'] for v in self.states.values()}
            old=inventory(*args,**{**values,'expected_ids':values['expected_ids']-ids}).observe()
            rows=[*old.containers,*[SimpleNamespace(container_id=v['Id'],status=v['State']['Status'],
                running=v['State']['Running']) for v in self.states.values()]]
            return SimpleNamespace(observe=lambda:SimpleNamespace(containers=tuple(rows)))
        self.enterContext(patch.object(resources,'DeploymentContainerInventory',side_effect=all_resources))
        self.driver=CompensationAttemptDriver(self.n.driver)

    def job(self,service,transition,*,attempt_id=None):
        self.assertIsNotNone(attempt_id);job=UpgradeJob(service,transition,attempt_id=attempt_id)
        job._inspect=Mock(side_effect=lambda name:self.states.get(attempt_id))
        def actual(**kwargs):
            if attempt_id not in self.states:raise ValueError('attempt absent')
            return self.states[attempt_id]
        job.inspected=Mock(side_effect=actual);job.inspected_terminal=Mock(side_effect=actual)
        def finish():
            self.starts+=1;self.n.applied=True;self.states[attempt_id]['State'].update(Status='exited',Running=False)
            if self.cut=='reply':raise OSError('synthetic attempt commit reply lost')
            return job.receipt(self.n.receipt(transition))
        def run(environment,*,on_created):
            self.creates+=1;identity=hashlib.sha256(('apply-attempt:'+attempt_id).encode()).hexdigest()
            self.states[attempt_id]={'Id':identity,'RestartCount':0,'State':{'Status':'created','Running':False,
                'Pid':0,'StartedAt':'0001-01-01T00:00:00Z'}}
            on_created(identity)
            if self.cut=='created':raise OSError('synthetic attempt cut before start')
            return finish()
        def start(identity,environment,*,check_current,before_start):
            self.assertEqual(self.states[attempt_id]['Id'],identity)
            check_current();before_start(identity);return finish()
        job.run=Mock(side_effect=run);job.start_existing=Mock(side_effect=start);return job

    def prepare(self,permit,*,fresh=True):
        queried=self.f.failed_reverse(permit);self.n.applied=False
        proof=self.f.engine.run(queried);self.assertEqual(proof.outcome,'not_committed')
        self.query=proof;self.queried=queried
        return self.n.regrant(queried,permit) if fresh else queried

    def retry(self,execution):return self.driver.retry(execution,confirmation='RETRY PROVEN UNCOMMITTED REVERSE')

    def preserved(self):
        self.f.preserved()
        self.assertEqual(self.q.versions.head(self.n.f.deployment),self.n.f.head)

    def test_new_attempt_commits_same_logical_transition_without_overwriting_original_cid_or_stdout(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.prepare(permit);logical=e.transition.document();scene=self.retry(e)
            self.assertEqual(scene.observation.native_epoch,3)
            self.assertEqual(len(scene.observation.attempt_ids),1)
            row=self.driver.records.record(e,e.row['id'])
            self.assertEqual(json.loads(row['result_doc'])['receipt']['transition']['request_id'],e.transition.request_id)
            self.assertEqual((e.step('database')['container_id'],e.step('database')['result']),('b'*64,None))
            self.assertEqual(e.transition.document(),logical)
            self.retry(e);self.assertEqual((self.starts,self.creates),(1,1))
            self.assertEqual(self.n.driver.apply(e).observation.native_epoch,3)
        self.assertEqual(self.n.f.p.f.ledger.summary()['active_operations'],2);self.preserved()

    def test_query_creator_cannot_use_the_same_grant_for_a_new_write_attempt(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.prepare(permit,fresh=False)
            with self.assertRaises(ValueError):self.retry(e)
            self.assertEqual((self.starts,self.creates),(0,0))
        self.preserved()

    def test_no_not_committed_proof_refuses_before_attempt_creation(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.f.failed_reverse(permit)
            with self.assertRaises(ValueError):self.retry(e)
            self.assertEqual((self.starts,self.creates),(0,0))
        self.preserved()

    def test_created_attempt_resumes_exact_cid_under_new_grant_and_records_actual_result_writer(self):
        self.cut='created'
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.prepare(permit)
            with self.assertRaises(OSError):self.retry(old)
            row=self.driver.records.record(old,old.row['id']);identity=row['container_id']
            new=self.n.regrant(old,permit);self.cut=None;scene=self.retry(new)
            row=self.driver.records.record(new,old.row['id'])
            self.assertEqual(row['container_id'],identity)
            self.assertEqual(json.loads(row['result_doc'])['writer_grant'],new.row['id'])
            self.assertEqual((self.starts,self.creates),(1,1));self.assertEqual(scene.observation.native_epoch,3)
            with self.assertRaises(InstallConflict):old.check()
        self.preserved()

    def test_committed_attempt_reply_loss_is_recovered_by_readonly_query_without_another_apply(self):
        self.cut='reply'
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.prepare(permit)
            with self.assertRaises(OSError):self.retry(old)
            self.assertIsNone(self.driver.records.record(old,old.row['id'])['result_doc'])
            new=self.n.regrant(old,permit);self.assertEqual(self.f.engine.run(new).outcome,'committed')
            self.assertEqual(self.n.driver.apply(new).observation.native_epoch,3)
            self.assertEqual((self.starts,self.creates),(1,1))
        self.preserved()

    def test_attempt_grant_cannot_be_reused_for_a_query_intent(self):
        self.cut='reply'
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.prepare(permit)
            with self.assertRaises(OSError):self.retry(e)
            before=self.f.engine.records.rows(e)
            with self.assertRaises(ValueError):self.f.engine.run(e)
            self.assertEqual([r['authentication'] for r in self.f.engine.records.rows(e)],
                [r['authentication'] for r in before])
            self.assertEqual((self.starts,self.creates),(1,1))
        self.preserved()

    def test_unknown_attempt_created_cid_does_not_authorize_name_adoption_or_recreation(self):
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.prepare(permit)
            with patch.object(self.driver.records,'observe',side_effect=OSError('synthetic attempt CID lost')):
                with self.assertRaises(OSError):self.retry(old)
            new=self.n.regrant(old,permit)
            with self.assertRaises(ValueError):self.retry(new)
            self.assertEqual((self.starts,self.creates),(0,1))
        self.preserved()

    def test_running_attempt_blocks_new_query_and_another_attempt(self):
        self.cut='created'
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.prepare(permit)
            with self.assertRaises(OSError):self.retry(old)
            self.states[old.row['id']]['State'].update(Status='running',Running=True)
            new=self.n.regrant(old,permit)
            with self.assertRaises(ValueError):self.f.engine.run(new)
            with self.assertRaises(ValueError):self.retry(new)
            self.assertEqual((self.starts,self.creates),(0,1))
        self.preserved()

    def test_exited_uncommitted_attempt_needs_a_newer_query_without_poisoning_the_journal(self):
        self.cut='reply'
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.prepare(permit)
            with self.assertRaises(OSError):self.retry(old)
            self.n.applied=False;new=self.n.regrant(old,permit)
            with self.assertRaises(ValueError):self.retry(new)
            self.assertEqual(len(self.driver.records.rows(new)),1)
            self.assertEqual((self.creates,self.starts),(1,1))
            self.assertEqual(self.f.engine.run(new).outcome,'not_committed')
            latest=self.n.regrant(new,permit);self.cut=None
            self.assertEqual(self.retry(latest).observation.native_epoch,3)
            self.assertEqual((self.creates,self.starts),(2,2))
            self.assertEqual(len(self.driver.records.rows(latest)),2)
        self.preserved()

    def test_finished_attempt_closes_its_own_metadata_after_reply_loss_even_when_future_space_is_low(self):
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.prepare(permit);audit=self.driver.records.audit
            def lost(execution,row,kind,extra):
                if kind=='completion':raise OSError('synthetic completion audit reply lost')
                return audit(execution,row,kind,extra)
            with patch.object(self.driver.records,'audit',side_effect=lost):
                with self.assertRaises(OSError):self.retry(old)
            row=self.driver.records.record(old,old.row['id']);saved=row['result_doc']
            self.assertIsNotNone(saved);self.assertIsNone(row['completion_doc'])
            new=self.n.regrant(old,permit)
            with patch.object(self.n.f.p.f.ledger,'_space',side_effect=CapacityError('synthetic future space unavailable')):
                with self.assertRaises(CapacityError):self.retry(new)
            row=self.driver.records.record(new,old.row['id'])
            self.assertEqual(row['result_doc'],saved);self.assertIsNotNone(row['completion_doc'])
            self.assertEqual((self.starts,self.creates),(1,1))
            self.assertEqual(self.n.f.p.f.ledger.summary()['active_operations'],2)
        self.preserved()

    def test_authenticated_but_foreign_writer_grant_cannot_be_used_as_attempt_completion(self):
        with self.q.coordinator.exclusive_operation() as permit:
            e=self.prepare(permit);self.retry(e)
            row=self.driver.records.record(e,e.row['id']);body=json.loads(row['result_doc'])
            body['writer_grant']=self.queried.row['id'];body['writer_auth']=self.queried.row['authentication']
            encoded=json.dumps(body,sort_keys=True,separators=(',',':'),ensure_ascii=False)
            auth=self.driver.records._mac(b'result',{'input':row['authentication'],
                'container_id':row['container_id'],'document':encoded})
            audit=json.loads(row['completion_doc']);audit['result_auth']=auth
            completion=json.dumps(audit,sort_keys=True,separators=(',',':'),ensure_ascii=False)
            with self.q.store._write() as db:
                db.execute('UPDATE upgrade_compensation_native_attempt SET result_doc=?,result_auth=?,completion_doc=?,completion_auth=? WHERE id=?',
                    [encoded,auth,completion,self.driver.records._mac(b'completion',{'document':completion}),row['id']])
            with self.assertRaisesRegex(ValueError,'另一授权'):self.n.driver.apply(e)
            self.assertEqual((self.starts,self.creates),(1,1))
        self.preserved()
