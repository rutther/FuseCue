"""Own readonly native child journal/ledger; no actual Docker/PG proof."""
import hashlib
import importlib.util
import inspect
import json
from pathlib import Path
import unittest
from unittest.mock import Mock,patch
from types import SimpleNamespace
import uuid

import test_upgrade_reconciliation as fixture
from tools.service_deployer.application_upgrades import UpgradeExecution
from tools.service_deployer.upgrade_job import UpgradeJob
from tools.service_deployer.upgrade_recovery import UpgradeRecoveryRequests,UpgradeRecoveryDecision


class UpgradeNativeInspectionTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('tools.service_deployer.upgrade_native_inspection'),
            'The new inspect child needs its own authenticated intent and small grant, never the dead original token')
        from tools.service_deployer.upgrade_native_inspection import UpgradeNativeInspection
        self.f=fixture.UpgradeReconciliationTests('test_missing_native_root_receipt_stays_unknown_even_if_job_exited')
        self.f.setUp();self.addCleanup(self.f.doCleanups);self.f.cut='after_native'
        self.p=self.f.p;self.q=self.f.q;self.context=self.p.context;self.registry=self.p.f.registry
        with patch.object(UpgradeExecution,'native_result',side_effect=OSError('original native reply lost')):
            self.failed=self.p.run_worker()
        self.assertEqual(self.failed['status'],'needs_recovery');self.assertTrue(self.p.native_finished)
        self.before=self.q._record(self.failed['id']);self.head=self.q.versions.head(self.context.version.deployment_id)
        self.ledger=self.p.f.ledger;self.capacity=self.ledger.summary()
        self.runtime_root=self.q.store.root/'owned-docker-metadata';self.runtime_root.mkdir(mode=0o700)
        self.engine=UpgradeNativeInspection(self.q,control_bytes=8*1024**2)
        self.enterContext(patch.object(self.engine,'_require_root'))
        self.info=self.enterContext(patch('tools.service_deployer.upgrade_native_inspection.runtime_root',
            return_value={'path':str(self.runtime_root),'device':self.runtime_root.stat().st_dev,
                'inode':self.runtime_root.stat().st_ino,'mount_id':''}))
        self.jobs=[];self.states={};self.proofs=[];self.executions=[]
        self.bad_receipt=False;self.interrupt=False;self.lose_cid=False;self.before_create=False
        self.started=0;self.persisted_before_start=False
        self.enterContext(patch('tools.service_deployer.upgrade_native_inspection.UpgradeJob',side_effect=self.job))
        self.inspect=self.normal
        self.requests=UpgradeRecoveryRequests(self.q,inspector=lambda e:self.inspect(e));self.q._recoveries=self.requests

    def job(self,service,transition,*,inspect=False,inspection_id=None,inspect_state=False):
        job=UpgradeJob(service,transition,inspect=inspect,inspection_id=inspection_id,inspect_state=inspect_state)
        if not inspect:
            job.inspected_terminal=Mock(return_value={'Id':'7'*64,'State':{'Status':'exited','Running':False,'ExitCode':137}})
            return job
        job._inspect=Mock(side_effect=lambda *args:self.states.get(inspection_id))
        def observed(**kwargs):
            row=self.states.get(inspection_id)
            if row is None:raise ValueError('owned inspection absent')
            return row
        job.inspected=Mock(side_effect=observed);job.inspected_terminal=Mock(side_effect=observed)
        def run(environment,*,on_created):
            current=self.executions[-1]
            with self.q.store._write() as db:
                row=db.execute('SELECT container_id FROM application_upgrade_native_inspection WHERE id=?',[inspection_id]).fetchone()
                self.persisted_before_start=row is not None and row[0] is None
            self.assertEqual(self.ledger.summary()['active_operations'],2)
            self.assertEqual(job.request_id,self.failed['id']);self.assertEqual(job.inspection_id,current.row['id'])
            if self.before_create:raise OSError('worker failed after reserve before create')
            identity=hashlib.sha256(inspection_id.encode()).hexdigest()
            self.states[inspection_id]={'Id':identity,'RestartCount':0,'State':{
                'Status':'created','Running':False,'StartedAt':'0001-01-01T00:00:00Z','ExitCode':0}}
            if self.lose_cid:raise OSError('create succeeded before CID registration')
            on_created(identity)
            if self.interrupt:
                self.requests.interrupt_running();raise OSError('worker interrupted before native inspect start')
            self.started+=1;self.states[inspection_id]['State'].update(Status='exited',ExitCode=0)
            value={'status':'completed','action':'inspect','transition':{**self.p.receipt(transition),'replayed':True}}
            if inspect_state:
                committed=getattr(self,'reported_commit',self.p.native_finished)
                value={'status':'observed','action':'inspect-state','observation':{'schema_version':1,
                    'request_id':transition.request_id,'installation_id':transition.installation_id,
                    'instance_id':transition.instance_id,'fingerprint':hashlib.sha256(transition.document()).hexdigest(),
                    'schema_hash':transition.schema_hash,'initialization_fingerprint':getattr(self,'observed_initialization','d'*64),
                    'outcome':'committed' if committed else 'not_committed',
                    'release_digest':transition.to_release if committed else transition.from_release,
                    'epoch':transition.to_epoch if committed else transition.from_epoch,
                    'transition':value['transition'] if committed else None}}
            if self.bad_receipt:value['observation' if inspect_state else 'transition']['fingerprint']='f'*64
            return job.receipt(value)
        job.run=Mock(side_effect=run);self.jobs.append(job)
        return job

    def normal(self,execution):
        self.executions.append(execution)
        proof=self.engine.run(execution,self.context,self.registry);self.proofs.append(proof)
        self.assertEqual(self.engine.run(execution,self.context,self.registry),proof)
        return UpgradeRecoveryDecision('resource_observation_required',False,'original_receipt_required')

    def submit(self,*,actor='c',session='d'):
        return self.requests.submit(str(uuid.uuid4()),self.failed['id'],self.context.version.deployment_id,
            self.failed['epoch'],actor_digest=actor*64,session_digest=session*64,confirmation='INSPECT ORIGINAL UPGRADE')

    def preserved(self):
        self.assertEqual(self.q._record(self.failed['id']),self.before)
        self.assertEqual(self.q.versions.head(self.context.version.deployment_id),self.head)
        with self.q.store._write() as db:
            self.assertIsNone(db.execute("SELECT result_doc FROM application_upgrade_step WHERE request_id=? AND step='database'",
                [self.failed['id']]).fetchone()[0])

    def test_own_intent_cid_receipt_and_grant_complete_without_changing_original(self):
        queued=self.submit();done=self.requests.run_next()
        self.assertEqual(done['status'],'succeeded');self.assertTrue(self.persisted_before_start)
        self.assertEqual(self.started,1);self.assertEqual(sum(job.run.called for job in self.jobs),1)
        proof=self.proofs[0]
        self.assertEqual(proof.inspection_id,queued['id']);self.assertEqual(proof.upgrade_id,self.failed['id'])
        self.assertEqual(proof.receipt['transition']['request_id'],self.failed['id'])
        self.assertEqual(self.ledger.summary(),self.capacity);self.preserved()
        with self.assertRaises(ValueError):self.engine.read(self.executions[0],self.context,self.registry,queued['id'])

    def test_native_inspection_accepts_shared_retained_deployment_context(self):
        from dataclasses import fields
        from tools.service_deployer.current_restored_application import RetainedDeploymentComponents
        self.context=RetainedDeploymentComponents(**{f.name:getattr(self.context,f.name)
            for f in fields(RetainedDeploymentComponents) if f.init})
        self.submit();done=self.requests.run_next()
        self.assertEqual(done['status'],'succeeded')
        self.assertEqual(self.started,1);self.preserved()

    def test_authenticated_inspection_ids_are_available_before_context_binding(self):
        old=self.submit();self.assertEqual(self.requests.run_next()['status'],'succeeded')
        started=self.started
        def observe(execution):
            self.executions.append(execution)
            self.assertIsNone(execution._inspection_binding)
            self.assertEqual(self.engine.resource_ids(execution),(self.states[old['id']]['Id'],))
            return UpgradeRecoveryDecision('resource_observation_required',False,'original_receipt_required')
        self.inspect=observe;self.submit(actor='e',session='f')
        self.assertEqual(self.requests.run_next()['status'],'succeeded')
        self.assertEqual(self.started,started);self.preserved()

    def test_authenticated_inspection_ids_reject_changed_original_binding(self):
        old=self.submit();self.assertEqual(self.requests.run_next()['status'],'succeeded')
        with self.q.store._write() as db:
            raw=dict(db.execute('SELECT * FROM application_upgrade_native_inspection WHERE id=?',[old['id']]).fetchone())
            value=json.loads(raw['document']);value['original_container_id']='f'*64
            document=json.dumps(value,sort_keys=True,separators=(',',':'))
            authentication=self.engine._mac(b'input',{'document':document})
            observation=self.engine._mac(b'cid',{'input':authentication,'container_id':raw['container_id']})
            # A valid envelope is still insufficient when it names another
            # original native job. No completed-result claim is retained.
            db.execute('UPDATE application_upgrade_native_inspection SET document=?,authentication=?,observation_auth=?,result_doc=NULL,result_auth=NULL,completion_auth=NULL WHERE id=?',
                [document,authentication,observation,old['id']])
        def observe(execution):
            with self.assertRaisesRegex(ValueError,'原转换'):
                self.engine.resource_ids(execution)
            return UpgradeRecoveryDecision('resource_observation_required',False,'original_receipt_required')
        self.inspect=observe;self.submit(actor='e',session='f')
        self.assertEqual(self.requests.run_next()['status'],'succeeded');self.preserved()

    def test_low_space_rejects_without_child_or_private_environment_and_new_authority_can_retry(self):
        from dataclasses import replace
        from tools.service_deployer.storage import StorageRegistry
        normal=StorageRegistry.discover
        with patch.object(StorageRegistry,'discover',lambda registry,key:replace(normal(registry,key),free_bytes=0)):
            first=self.submit();done=self.requests.run_next()
        self.assertEqual(done['status'],'failed');self.assertEqual(self.started,0)
        self.assertFalse(any(job.run.called for job in self.jobs));self.assertEqual(self.ledger.summary(),self.capacity)
        self.preserved();self.submit(actor='e',session='f')
        self.assertEqual(self.requests.run_next()['status'],'succeeded');self.assertEqual(self.started,1)
        self.preserved()

    def test_docker_metadata_on_unaccounted_device_is_rejected_before_intent_or_grant(self):
        self.info.return_value={**self.info.return_value,'device':self.registry.discover('control').device+1}
        self.submit();done=self.requests.run_next()
        self.assertEqual(done['status'],'failed');self.assertFalse(any(job.run.called for job in self.jobs))
        self.assertEqual(self.ledger.summary(),self.capacity)
        with self.q.store._write() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM application_upgrade_native_inspection').fetchone()[0],0)
        self.preserved()

    def retire_and_retry(self,old):
        self.interrupt=False;self.lose_cid=False;self.bad_receipt=False
        def retire(execution):
            self.executions.append(execution)
            self.engine.retire(execution,self.context,self.registry,old['id'],confirmation='RETIRE READONLY INSPECTION')
            self.assertEqual(self.engine.resource_ids(execution),tuple(sorted(row['Id'] for row in self.states.values())))
            proof=self.engine.run(execution,self.context,self.registry);self.proofs.append(proof)
            return UpgradeRecoveryDecision('resource_observation_required',False,'original_receipt_required')
        self.inspect=retire;new=self.submit(actor='e',session='f');done=self.requests.run_next()
        self.assertEqual((done['id'],done['status']),(new['id'],'succeeded'))
        self.assertEqual(self.ledger.summary(),self.capacity);self.preserved()
        return new

    def test_interrupted_created_child_is_retired_by_new_authority_not_restarted(self):
        self.interrupt=True;old=self.submit();done=self.requests.run_next()
        self.assertEqual(done['status'],'needs_recovery');self.assertEqual(self.started,0)
        self.assertEqual(self.ledger.summary()['active_operations'],2)
        self.retire_and_retry(old);self.assertEqual(self.started,1)
        old_job=next(j for j in self.jobs if j.inspection_id==old['id'])
        self.assertEqual(old_job.run.call_count,1)

    def test_lost_created_cid_gets_separate_discovery_audit_without_forging_old_observation(self):
        self.lose_cid=True;old=self.submit();self.assertEqual(self.requests.run_next()['status'],'failed')
        self.assertEqual(self.started,0);self.retire_and_retry(old)
        with self.q.store._write() as db:
            self.assertIsNone(db.execute('SELECT container_id FROM application_upgrade_native_inspection WHERE id=?',[old['id']]).fetchone()[0])
            doc=json.loads(db.execute('SELECT document FROM application_upgrade_native_inspection_retirement WHERE inspection_id=?',[old['id']]).fetchone()[0])
        self.assertEqual(doc['observed_container_id'],self.states[old['id']]['Id'])
        self.assertEqual(doc['actor_hash'],'e'*64);self.assertFalse(doc['native_receipt_verified'])

    def test_bad_native_reply_retains_own_hold_until_explicit_readonly_retirement(self):
        self.bad_receipt=True;old=self.submit();self.assertEqual(self.requests.run_next()['status'],'failed')
        self.assertEqual(self.started,1);self.assertEqual(self.ledger.summary()['active_operations'],2)
        self.retire_and_retry(old);self.assertEqual(self.started,2)

    def test_unresolved_old_inspection_blocks_fresh_child_until_retired(self):
        self.bad_receipt=True;self.submit();self.assertEqual(self.requests.run_next()['status'],'failed')
        count=self.started;self.bad_receipt=False;self.submit(actor='e',session='f')
        self.assertEqual(self.requests.run_next()['status'],'failed');self.assertEqual(self.started,count)
        self.assertEqual(self.ledger.summary()['active_operations'],2);self.preserved()

    def test_prior_finished_probe_with_missing_ledger_blocks_new_child_before_create(self):
        old=self.submit();self.assertEqual(self.requests.run_next()['status'],'succeeded')
        with self.ledger._write() as db:
            self.assertEqual(db.execute('DELETE FROM capacity_claim WHERE operation_id=?',[old['id']]).rowcount,1)
        self.submit(actor='e',session='f')
        self.assertEqual(self.requests.run_next()['status'],'failed')
        self.assertEqual(self.started,1);self.preserved()

    def test_prior_finished_probe_with_active_ledger_blocks_new_child_before_create(self):
        old=self.submit();self.assertEqual(self.requests.run_next()['status'],'succeeded')
        with self.ledger._write() as db:
            db.execute("UPDATE capacity_claim SET state='active',cursor=0 WHERE operation_id=?",[old['id']])
        self.submit(actor='e',session='f')
        self.assertEqual(self.requests.run_next()['status'],'failed')
        self.assertEqual(self.started,1)
        self.assertEqual(sum(job.run.called for job in self.jobs),1)
        self.assertEqual(self.ledger.summary()['active_operations'],2)
        self.preserved()

    def test_lost_capacity_completion_keeps_receipt_and_new_audit_closes_only_owned_hold(self):
        old=self.submit()
        with patch.object(self.ledger,'complete',side_effect=OSError('own ledger completion reply lost')):
            self.assertEqual(self.requests.run_next()['status'],'failed')
        with self.q.store._write() as db:
            self.assertIsNotNone(db.execute('SELECT result_doc FROM application_upgrade_native_inspection WHERE id=?',[old['id']]).fetchone()[0])
        self.retire_and_retry(old);self.assertEqual(self.started,2)

    def test_capacity_commit_with_lost_reply_is_read_back_without_releasing_original(self):
        old=self.submit();complete=self.ledger.complete
        def lost(*args,**kwargs):
            complete(*args,**kwargs);raise OSError('own completion committed; reply lost')
        with patch.object(self.ledger,'complete',side_effect=lost):
            self.assertEqual(self.requests.run_next()['status'],'failed')
        self.assertEqual(self.ledger.summary(),self.capacity)
        self.retire_and_retry(old);self.assertEqual(self.started,2)

    def test_new_authority_cannot_retire_an_inspection_that_is_still_running(self):
        self.bad_receipt=True;old=self.submit();self.assertEqual(self.requests.run_next()['status'],'failed')
        self.states[old['id']]['State'].update(Status='running',Running=True)
        def retire(execution):
            self.engine.retire(execution,self.context,self.registry,old['id'],confirmation='RETIRE READONLY INSPECTION')
            raise AssertionError('Running readonly child must not be retired')
        self.inspect=retire;self.submit(actor='e',session='f')
        self.assertEqual(self.requests.run_next()['status'],'failed')
        self.assertEqual(self.ledger.summary()['active_operations'],2);self.assertEqual(self.started,1)
        with self.q.store._write() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM application_upgrade_native_inspection_retirement WHERE inspection_id=?',[old['id']]).fetchone())
        self.preserved()

    def test_result_tampering_is_rejected_even_while_current_recovery_is_authorized(self):
        def inspect(execution):
            self.executions.append(execution);self.engine.run(execution,self.context,self.registry)
            with self.q.store._write() as db:
                db.execute("UPDATE application_upgrade_native_inspection SET result_doc='{}' WHERE id=?",[execution.row['id']])
            with self.assertRaises(ValueError):self.engine.read(execution,self.context,self.registry,execution.row['id'])
            return UpgradeRecoveryDecision('resource_observation_required',False,'original_receipt_required')
        self.inspect=inspect;self.submit();self.assertEqual(self.requests.run_next()['status'],'succeeded')
        self.preserved()

    def test_fixed_native_receipt_drives_full_after_phase_with_own_child_in_inventory(self):
        self.full_phase()

    def test_full_phase_keeps_retired_unregistered_child_and_new_receipt_child_in_inventory(self):
        self.lose_cid=True;old=self.submit();self.assertEqual(self.requests.run_next()['status'],'failed')
        self.lose_cid=False
        self.full_phase(retire=old)
        with self.q.store._write() as db:
            self.assertIsNone(db.execute('SELECT container_id FROM application_upgrade_native_inspection WHERE id=?',
                [old['id']]).fetchone()[0])
            audit=json.loads(db.execute('SELECT document FROM application_upgrade_native_inspection_retirement WHERE inspection_id=?',
                [old['id']]).fetchone()[0])
        self.assertEqual(audit['observed_container_id'],self.states[old['id']]['Id'])
        self.assertFalse(audit['native_receipt_verified'])

    def test_full_phase_keeps_finished_reservation_for_retired_never_created_probe(self):
        self.before_create=True;old=self.submit();self.assertEqual(self.requests.run_next()['status'],'failed')
        self.assertEqual(self.ledger.summary()['active_operations'],2)
        self.assertNotIn(old['id'],self.states);self.before_create=False
        self.full_phase(retire=old)
        with self.q.store._write() as db:
            audit=json.loads(db.execute('SELECT document FROM application_upgrade_native_inspection_retirement WHERE inspection_id=?',
                [old['id']]).fetchone()[0])
        self.assertEqual(audit['kind'],'not_started_no_child');self.assertIsNone(audit['observed_container_id'])

    def full_phase(self,*,retire=None,expected_phase='after_native',expected_status='succeeded'):
        self.assertIn('native_inspection',inspect.signature(self.f.Inspector).parameters,
            'The fixed receipt must join the real phase inspector, not remain an unused helper')
        inspector=self.f.Inspector(self.q,self.p.resumes,self.p.f.producer,native_inspection=self.engine)
        def observed(execution):
            self.executions.append(execution)
            if retire is not None:
                self.engine.retire(execution,self.context,self.registry,retire['id'],confirmation='RETIRE READONLY INSPECTION')
            return inspector(execution)
        self.inspect=observed
        base_inventory=self.p.inventory
        def inventory(*args,**values):
            owned={row['Id']:row for row in self.states.values()}
            filtered={**values,'expected_ids':frozenset(values['expected_ids']-set(owned))}
            rows=[SimpleNamespace(container_id=r.container_id,status='exited',running=False) if r.container_id=='7'*64
                else r for r in base_inventory(*args,**filtered).observe().containers]
            rows.extend(SimpleNamespace(container_id=identity,status=owned[identity]['State']['Status'],
                running=owned[identity]['State']['Running']) for identity in values['expected_ids']&set(owned))
            return Mock(observe=Mock(return_value=SimpleNamespace(containers=tuple(rows))))
        def original(service,transition):
            job=self.job(service,transition)
            job.inspected=Mock(side_effect=ValueError('original native exited137'))
            return job
        with patch('tools.service_deployer.upgrade_reconciliation.UpgradeJob',side_effect=original),patch(
                'tools.service_deployer.upgrade_resources.UpgradeJob',side_effect=original),patch(
                'tools.service_deployer.upgrade_resources.DeploymentContainerInventory',side_effect=inventory):
            queued=self.submit(actor='e',session='f');done=self.requests.run_next()
        self.assertEqual(done['status'],expected_status)
        if expected_status!='succeeded':
            self.assertIsNone(done['result']);self.assertEqual(self.ledger.summary(),self.capacity);self.preserved();return
        self.assertEqual(done['result']['stage'],expected_phase);self.assertTrue(done['result']['resources_verified'])
        self.assertEqual(done['result']['observation']['resources'],5+len(self.states))
        self.assertEqual(done['result']['observation']['inspection_ids'],sorted(row['Id'] for row in self.states.values()))
        self.assertEqual(self.started,1);self.assertEqual(self.ledger.summary(),self.capacity);self.preserved()
