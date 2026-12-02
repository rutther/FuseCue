"""Actual authenticated Root journal; signed fixture release, no Docker/PG IO."""
import hashlib
import json
import unittest

import test_application_upgrade_requests as fixture
from tools.service_deployer.release import (CHANNEL_SWITCH_MAINTENANCE_CAPABILITY,
    release_document,verify_release)


def business_fixture(f):
    """Sign a synthetic capability-7 target; never mutate a verified manifest."""
    c=f.c
    for name in ('identity/management/commands/service_business.py',
            'tools/service_deployer/business_maintenance.py','tools/service_deployer/business_admission.py',
            'service/business_admission.py','siteos_conversations/admission.py',
            'tools/service_deployer/transition_state.py'):
        p=c.after.root/name;p.parent.mkdir(parents=True,exist_ok=True)
        p.write_text('# signed synthetic command boundary; never executed\n',encoding='utf-8')
    document=release_document(c.after.root,version=c.after.version,required_bytes=65536,
        capabilities=(*c.after.capabilities,'service-native-state-inspection-v1',CHANNEL_SWITCH_MAINTENANCE_CAPABILITY))
    c.after=verify_release(c.after.root,document,c.f.key.sign(b'SiteOS.Service.Release.v1\0'+document),c.f.public)
    c.runtimes[c.after.digest]=c.runtime(c.after)
    c.catalog=c.Catalog({c.before.digest:c.before,c.after.digest:c.after},
        {key:c.runtimes[key] for key in (c.before.digest,c.after.digest)})
    f.queue.catalog=c.catalog;f.values['target_release']=c.after.digest


class UpgradeBusinessStepsTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.ApplicationUpgradeRequestTests('test_worker_publishes_new_generation_and_terminal_state_atomically')
        self.f.setUp();self.addCleanup(self.f.doCleanups)
        business_fixture(self.f);self.q=self.f.queue

    def contract(self,e,action):
        return {'name':'siteos-cv-job-'+hashlib.sha256((e.row['id']+':business_'+action).encode()).hexdigest()[:24],
            'image_id':self.q.catalog.driver(e.approval)[1].image_id,
            'transition_hash':hashlib.sha256(e.transition.document()).hexdigest(),'action':action}

    def value(self,e,action,**change):
        t=e.transition
        return {'schema_version':1,'request_id':t.request_id,'installation_id':t.installation_id,
            'instance_id':t.instance_id,'contract_hash':hashlib.sha256(t.document()).hexdigest(),
            'release_digest':t.from_release,'epoch':t.from_epoch,
            'state':'closed' if action=='close' else 'paused','snapshot_hash':'a'*64,
            'accounts':3,'replayed':False,**change}

    def close(self,e):
        e.intent('business_close',self.contract(e,'close'));e.observe('business_close','4'*64)
        e.business_result('close',self.value(e,'close'))

    def phases(self,e):
        from tools.service_deployer.upgrade_resources import UpgradePhaseResources
        # Only the metadata phase classifier is under test here, not physical IO.
        observer=object.__new__(UpgradePhaseResources);observer.execution=e
        return observer

    def test_phase_records_include_both_fixed_children_and_keep_created_pause_unproven(self):
        self.f.submit()
        def execute(e):
            e.begin();self.f.backup(e);observer=self.phases(e)
            self.assertEqual(set(observer._steps('before_stop')),{'backup'})
            self.close(e)
            self.assertEqual(set(observer._steps('before_stop')),{'backup','business_close'})
            e.intent('old_application',{'container_id':e.original.container_id,'image_id':e.original.image_id})
            e.stopped({'container_id':e.original.container_id,'stopped':True})
            e.intent('business_pause',self.contract(e,'pause'));e.observe('business_pause','5'*64)
            self.assertIsNone(observer._steps('quiescent')['business_pause']['result'])
            e.business_result('pause',self.value(e,'pause'))
            self.assertEqual(observer._steps('quiescent')['business_pause']['result'],self.value(e,'pause'))
            raise ValueError('fixture ends before native IO')
        self.f.backend.execute.side_effect=execute
        row=self.q.run_next();self.assertEqual(row['status'],'needs_recovery')
        with self.q.store._write() as db:
            self.assertIsNotNone(db.execute("SELECT result_doc FROM application_upgrade_step WHERE request_id=? AND step='business_pause'",[row['id']]).fetchone())

    def test_signed_business_release_cannot_stop_before_persistent_closed_receipt(self):
        self.f.submit()
        def execute(e):
            e.begin();self.f.backup(e)
            with self.assertRaises(ValueError):
                e.intent('old_application',{'container_id':e.original.container_id,'image_id':e.original.image_id})
            self.close(e)
            e.intent('old_application',{'container_id':e.original.container_id,'image_id':e.original.image_id})
            e.stopped({'container_id':e.original.container_id,'stopped':True})
            e.intent('business_pause',self.contract(e,'pause'));e.observe('business_pause','5'*64)
            with self.assertRaises(ValueError):
                e.business_result('pause',self.value(e,'pause',snapshot_hash='b'*64))
            e.business_result('pause',self.value(e,'pause'))
            raise ValueError('fixture ends before native IO')
        self.f.backend.execute.side_effect=execute
        row=self.q.run_next();self.assertEqual(row['status'],'needs_recovery')
        with self.q.store._write() as db:
            steps={r['step']:dict(r) for r in db.execute('SELECT * FROM application_upgrade_step WHERE request_id=?',[row['id']])}
        self.assertEqual(set(steps),{'backup','business_close','old_application','business_pause'})
        self.assertEqual(json.loads(steps['business_pause']['result_doc'])['snapshot_hash'],'a'*64)
        self.assertEqual(self.q.versions.head(self.f.v.base.deployment_id),self.f.head)

    def test_closed_is_not_drained_and_foreign_or_target_receipt_cannot_authorize_native(self):
        self.f.submit()
        def execute(e):
            e.begin();self.f.backup(e);self.close(e)
            e.intent('old_application',{'container_id':e.original.container_id,'image_id':e.original.image_id})
            e.stopped({'container_id':e.original.container_id,'stopped':True})
            t=e.transition
            native={'name':'siteos-cv-job-'+hashlib.sha256((t.request_id+':transition_release').encode()).hexdigest()[:24],
                'image_id':self.q.catalog.driver(e.approval)[1].image_id,
                'transition_hash':hashlib.sha256(t.document()).hexdigest()}
            with self.assertRaises(ValueError):e.intent('database',native)
            e.intent('business_pause',self.contract(e,'pause'))
            with self.assertRaises(ValueError):e.observe('business_pause','4'*64)
            e.observe('business_pause','5'*64)
            for change in ({'state':'closed'},{'release_digest':t.to_release,'epoch':t.to_epoch},
                    {'accounts':4},{'replayed':True,'snapshot_hash':'f'*64}):
                with self.subTest(change=change),self.assertRaises(ValueError):
                    e.business_result('pause',self.value(e,'pause',**change))
            e.business_result('pause',self.value(e,'pause'))
            e.intent('database',native)
            with self.assertRaises(ValueError):e.observe('database','4'*64)
            e.observe('database','7'*64)
            raise ValueError('fixture ends before native IO')
        self.f.backend.execute.side_effect=execute
        row=self.q.run_next();self.assertEqual(row['status'],'needs_recovery')
        with self.q.store._write() as db:
            step=db.execute("SELECT container_id FROM application_upgrade_step WHERE request_id=? AND step='database'",[row['id']]).fetchone()
            self.assertIsNotNone(step);self.assertEqual(step[0],'7'*64)

    def test_business_intent_requires_signed_capability_and_exact_command(self):
        self.f.submit()
        def execute(e):
            e.begin();self.f.backup(e)
            for change in ({'action':'restore'},{'image_id':e.original.image_id},{'name':'foreign-child'}):
                with self.subTest(change=change),self.assertRaises(ValueError):
                    e.intent('business_close',{**self.contract(e,'close'),**change})
            self.close(e)
            with self.assertRaises(ValueError):e.business_result('restore',self.value(e,'close'))
            with self.assertRaises(ValueError):e.observe('backup','4'*64)
            raise ValueError('fixture ends before stop')
        self.f.backend.execute.side_effect=execute
        row=self.q.run_next();self.assertEqual(row['status'],'needs_recovery')
        with self.q.store._write() as db:
            self.assertIsNotNone(db.execute("SELECT result_hash FROM application_upgrade_step WHERE request_id=? AND step='business_close'",[row['id']]).fetchone())

    def test_original_recovery_snapshot_includes_business_children_without_rewriting_them(self):
        self.f.submit()
        def execute(e):
            e.begin();self.f.backup(e);self.close(e)
            raise OSError('lost controller after closed receipt')
        self.f.backend.execute.side_effect=execute
        row=self.q.run_next();self.assertEqual(row['status'],'needs_recovery')
        recovery=self.q.recoveries
        with self.q.store._write() as db:
            before=[tuple(r) for r in db.execute('SELECT * FROM application_upgrade_step ORDER BY step')]
            parent,version,root,snapshot=recovery._state(db,row['id'],row['deployment_id'],'c'*64,'d'*64)
            after=[tuple(r) for r in db.execute('SELECT * FROM application_upgrade_step ORDER BY step')]
        self.assertEqual(before,after);self.assertEqual(parent['id'],row['id'])
        self.assertEqual(len(snapshot),64);self.assertEqual(version.deployment_id,row['deployment_id'])
