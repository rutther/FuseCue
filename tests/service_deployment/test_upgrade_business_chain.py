"""Real Root/observer/common chain; Docker and PG transports are synthetic."""
import hashlib
from types import SimpleNamespace
import unittest
from unittest.mock import patch,Mock

import test_upgrade_phase_resources as fixture
from test_upgrade_business_steps import business_fixture


class UpgradeBusinessChainTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.UpgradePhaseResourcesTests('test_full_normal_phase_chain_checks_stopped_old_app_and_original_backup_native_new_app')
        self.f.setUp();self.addCleanup(self.f.doCleanups)
        business_fixture(self.f.main.f);self.q=self.f.q
        self.f.main.backend.catalog=self.q.catalog
        self.created=set();self.finished=set();self.after_close=None
        self.enterContext(patch('tools.service_deployer.business_maintenance_job.BusinessMaintenanceJob.run',autospec=True,side_effect=self.run_job))
        self.enterContext(patch('tools.service_deployer.business_maintenance_job.BusinessMaintenanceJob.inspected',autospec=True,side_effect=self.inspect_job))
        self.enterContext(patch('tools.service_deployer.upgrade_resources.DeploymentContainerInventory',side_effect=self.inventory))

    @staticmethod
    def cid(action):return ('4' if action=='close' else '5')*64

    def inspect_job(self,job,**kw):
        action=job.business_action
        return {'Id':self.cid(action),'State':{'Status':'exited' if action in self.finished else 'created','Running':False}}

    def run_job(self,job,environment,*,on_created):
        action=job.business_action;t=job.transition
        self.assertEqual(environment['CONVERSATIONS_DB_USER'],'migrator')
        self.created.add(action);on_created(self.cid(action))
        self.finished.add(action);self.f.main.calls.append(action)
        if action=='close' and self.after_close is not None:self.after_close()
        return {'maintenance':{'schema_version':1,'request_id':t.request_id,
            'installation_id':t.installation_id,'instance_id':t.instance_id,
            'contract_hash':hashlib.sha256(t.document()).hexdigest(),
            'release_digest':t.from_release,'epoch':t.from_epoch,
            'state':'closed' if action=='close' else 'paused','snapshot_hash':'a'*64,
            'accounts':3,'replayed':False}}

    def inventory(self,*args,**kw):
        business={self.cid(a):('exited' if a in self.finished else 'created') for a in self.created}
        base=self.f.inventory(*args,**{**kw,'expected_ids':kw['expected_ids']-set(business)})
        rows=list(base.observe.return_value.containers)
        rows.extend(SimpleNamespace(container_id=cid,status=status,running=False) for cid,status in business.items())
        result=Mock();result.observe.return_value=SimpleNamespace(containers=tuple(rows));return result

    def test_chain_closes_before_stop_and_proves_drain_before_native(self):
        row=self.f.run_worker()
        self.assertEqual(self.f.main.calls,['close','stop','pause','native','start'])
        self.assertEqual(row['status'],'succeeded')
        with self.q.store._write() as db:
            names={r[0] for r in db.execute('SELECT step FROM application_upgrade_step WHERE request_id=?',[row['id']])}
        self.assertEqual(names,{'backup','business_close','old_application','business_pause','database','new_application'})
        # Candidate publication alone is not proof the original channels reopened.
        self.assertEqual(self.f.f.ledger.summary()['active_operations'],1)

    def test_unknown_resource_before_any_close_blocks_old_stop(self):
        self.f.unknown_at='before_stop'
        # The initial before_stop inventory fails before closing any business.
        row=self.f.run_worker();self.assertEqual(row['status'],'needs_recovery')
        self.assertEqual(self.f.main.calls,[])
        self.assertTrue(self.f.old_running)

    def test_unknown_resource_appearing_after_close_keeps_old_app_and_original_snapshot(self):
        def unknown():self.f.unknown_at='before_stop'
        self.after_close=unknown
        row=self.f.run_worker();self.assertEqual(row['status'],'needs_recovery')
        self.assertEqual(self.f.main.calls,['close']);self.assertTrue(self.f.old_running)
        with self.q.store._write() as db:
            receipt=db.execute("SELECT result_doc FROM application_upgrade_step WHERE request_id=? AND step='business_close'",[row['id']]).fetchone()
            self.assertIsNotNone(receipt[0])
        self.assertEqual(self.f.f.ledger.summary()['active_operations'],1)

    def test_lost_close_reply_keeps_exact_child_and_does_not_stop_or_replay(self):
        def lost():raise OSError('synthetic close reply lost')
        self.after_close=lost
        row=self.f.run_worker();self.assertEqual(row['status'],'needs_recovery')
        self.assertEqual(self.f.main.calls,['close']);self.assertTrue(self.f.old_running)
        with self.q.store._write() as db:
            step=db.execute("SELECT container_id,result_doc FROM application_upgrade_step WHERE request_id=? AND step='business_close'",[row['id']]).fetchone()
            self.assertEqual(tuple(step),('4'*64,None))
        self.assertIsNone(self.q.run_next());self.assertEqual(self.f.main.calls,['close'])

    def test_cleanup_only_cannot_release_budget_while_business_still_closed(self):
        from tools.service_deployer.upgrade_capacity import UpgradeCapacity
        row=self.f.run_worker();self.assertEqual(row['status'],'succeeded')
        head=self.q.versions.head(row['deployment_id']);version=head['version']
        verify=Mock(return_value={'head_fingerprint':head['fingerprint'],
            'container_id':version['container_id'],'release_digest':version['release_digest'],
            'native_epoch':version['pg_epoch'],'resources_unchanged':True})
        with self.q.coordinator.exclusive_operation() as permit,self.assertRaises(ValueError):
            UpgradeCapacity.finish_published(self.q,row['id'],self.f.f.registry,permit=permit,
                actor_digest='c'*64,session_digest='d'*64,verify_current=verify)
        self.assertEqual(self.f.f.ledger.summary()['active_operations'],1)
        verify.assert_not_called()
