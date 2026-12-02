"""Private scheduler composes real compensation engines and authenticated state."""
import importlib
import json
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import test_upgrade_compensation_publication as fixture


class UpgradeWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.CompensationPublicationTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.q=self.f.q
        self.o=self.q.compensations
        self.workflow=importlib.import_module('tools.service_deployer.upgrade_workflow').UpgradeWorkflow(self.f.f.driver)

    def queue(self):
        source=self.f.f.n.f
        plan=self.o.propose(str(uuid.uuid4()),source.failed['id'],source.deployment,source.failed['epoch'],
            actor_digest='c'*64,session_digest='d'*64,confirmation='COMPENSATE ORIGINAL UPGRADE')
        epoch=self.o.maintenance_epoch(plan['id'],actor_digest='c'*64,session_digest='d'*64)
        grant=self.o.authorize(str(uuid.uuid4()),plan['id'],epoch,actor_digest='c'*64,session_digest='d'*64,
            confirmation='AUTHORIZE ORIGINAL COMPENSATION')
        self.f.f.operation=plan['id']
        return plan,grant

    def test_queued_grant_reaches_published_compatible_code_without_marking_original_successful(self):
        plan,grant=self.queue()
        original=self.q._record(self.f.f.n.f.failed['id'])
        result=self.workflow.run_next()
        self.assertEqual(result['id'],grant['id'])
        self.assertEqual(result['status'],'succeeded')
        self.assertEqual(result['result']['state'],'published')
        self.assertTrue(result['result']['maintenance_pending'])
        self.assertEqual(self.q._record(original['id']),original)
        self.assertEqual(self.q.versions.head(plan['deployment_id'])['version']['generation_id'],plan['id'])
        self.assertIsNone(self.workflow.run_next())

    def test_application_interruption_fences_grant_and_new_grant_resumes_without_duplicate_native(self):
        plan,_=self.queue()
        self.f.f.cut='created'
        stopped=self.workflow.run_next()
        self.assertEqual(stopped['status'],'needs_recovery')
        self.assertIsNone(self.workflow.run_next())
        epoch=self.o.maintenance_epoch(plan['id'],actor_digest='c'*64,session_digest='d'*64)
        self.o.authorize(str(uuid.uuid4()),plan['id'],epoch,actor_digest='c'*64,session_digest='d'*64,
            confirmation='AUTHORIZE ORIGINAL COMPENSATION')
        self.f.f.cut=None
        result=self.workflow.run_next()
        self.assertEqual(result['status'],'succeeded')
        self.assertEqual((self.f.f.creates,self.f.f.starts,self.f.f.n.starts),(1,1,1))

    def test_committed_publication_lost_reply_is_read_back_and_not_interrupted(self):
        self.queue()
        append=self.q.versions.append_compensated
        def lost(*args,**kwargs):
            append(*args,**kwargs)
            raise OSError('synthetic commit reply lost, never log secrets')
        with patch.object(self.q.versions,'append_compensated',side_effect=lost):
            result=self.workflow.run_next()
        self.assertEqual(result['status'],'succeeded')
        self.assertEqual(result['result']['state'],'published')
        self.assertIsNone(self.workflow.run_next())

    def test_revoked_authority_rejects_before_claim_without_running_engines_or_busy_loop(self):
        _,grant=self.queue()
        with patch.object(self.q,'authorize',side_effect=PermissionError('private reason')):
            result=self.workflow.run_next()
        self.assertEqual(result['status'],'rejected')
        self.assertNotIn('private reason',json.dumps(result))
        self.assertIsNone(self.workflow.run_next())
        self.assertEqual((self.f.f.creates,self.f.f.starts,self.f.f.n.starts),(0,0,0))
        with self.q.store._write() as db:
            saved=self.o._grant(db,grant['id'])
        self.assertIsNone(saved['root_epoch'])

    def test_unconfigured_agent_does_not_advertise_normal_upgrade_as_ready(self):
        from tools.service_deployer.agent import DeploymentAgent
        agent=DeploymentAgent(self.q.coordinator,{},upgrade_catalog=self.q.catalog)
        agent._application_upgrades=self.q
        agent._upgrade_workflow=self.workflow
        agent._restore_activations=SimpleNamespace(adapter=None)
        self.queue()
        result=agent.run_next()
        self.assertEqual(result['status'],'succeeded')
        agent.storage.roots={}
        agent.coordinator.releases={}
        self.assertFalse(agent.dispatch('catalog',{})['application_upgrade_control']['execution_ready'])

    def agent(self):
        from tools.service_deployer.agent import DeploymentAgent
        value=DeploymentAgent(self.q.coordinator,{},upgrade_catalog=self.q.catalog)
        value._application_upgrades=self.q
        value._upgrade_workflow=self.workflow
        return value

    def test_rpc_proposes_and_queues_with_idempotency_but_only_worker_executes(self):
        agent=self.agent()
        source=self.f.f.n.f
        binding={'actor_digest':'c'*64,'session_digest':'d'*64}
        propose={**binding,'request_key':str(uuid.uuid4()),'original_id':source.failed['id'],
                 'deployment_id':source.deployment,'expected_epoch':source.failed['epoch'],
                 'confirmation':'COMPENSATE ORIGINAL UPGRADE'}
        plan=agent.dispatch('application_compensation_propose',propose)
        self.assertEqual(agent.dispatch('application_compensation_propose',propose),plan)
        self.f.f.operation=plan['id']
        epoch=agent.dispatch('application_compensation_epoch',{**binding,'operation_id':plan['id']})
        authorization={**binding,'request_key':str(uuid.uuid4()),'operation_id':plan['id'],
                       'expected_epoch':epoch,'confirmation':'AUTHORIZE ORIGINAL COMPENSATION'}
        grant=agent.dispatch('application_compensation_authorize',authorization)
        self.assertEqual(agent.dispatch('application_compensation_authorize',authorization),grant)
        self.assertEqual((self.f.f.creates,self.f.f.starts,self.f.f.n.starts),(0,0,0))
        self.assertEqual(agent.dispatch('application_compensation_grant',{**binding,'grant_id':grant['id']}),grant)
        self.assertEqual(agent.run_next()['status'],'succeeded')

    def test_rpc_rejects_execution_and_arbitrary_parameters(self):
        agent=self.agent()
        for method,values in (
            ('application_compensation_execute',{}),
            ('application_compensation_propose',{'command':'untrusted'}),
            ('application_compensation_authorize',{'image':'untrusted'}),
        ):
            with self.subTest(method=method),self.assertRaises(ValueError):
                agent.dispatch(method,values)
        self.assertEqual((self.f.f.creates,self.f.f.starts,self.f.f.n.starts),(0,0,0))

    def test_grant_expiring_during_claim_does_not_crash_or_requeue(self):
        from tools.service_deployer.state import InstallConflict
        self.queue()
        def expired(*args,**kwargs):
            with patch('tools.service_deployer.upgrade_compensation_state.time.time',return_value=10**12):
                self.o.expire_queued()
            raise InstallConflict('expired at claim boundary')
        with patch.object(self.o,'claim',side_effect=expired):
            result=self.workflow.run_next()
        self.assertEqual(result['status'],'expired')
        self.assertIsNone(self.workflow.run_next())

    def test_authority_revoked_after_publication_does_not_undo_or_interrupt_commit(self):
        self.queue()
        append=self.q.versions.append_compensated
        def revoked(*args,**kwargs):
            value=append(*args,**kwargs)
            self.q.authorize=lambda *a,**k:(_ for _ in ()).throw(PermissionError('private revocation reason'))
            return value
        with patch.object(self.q.versions,'append_compensated',side_effect=revoked):
            result=self.workflow.run_next()
        self.assertEqual(result['status'],'succeeded')
        self.assertEqual(result['error_code'],'published_read_authorization_required')
        self.assertNotIn('private revocation reason',json.dumps(result))
        self.assertIsNone(self.workflow.run_next())

    def test_worker_startup_fences_killed_grant_and_resumes_same_compensation(self):
        plan,grant=self.queue()
        with patch.object(self.workflow.application,'start',side_effect=SystemExit('synthetic worker death')):
            with self.assertRaises(SystemExit):self.workflow.run_next()
        self.assertEqual(self.f.f.n.starts,1)
        self.q.interrupt_running()
        with self.q.store._write() as db:
            old=self.o._grant(db,grant['id'])
        self.assertEqual(old['status'],'needs_recovery')
        self.assertIsNone(old['token_hash'])
        epoch=self.o.maintenance_epoch(plan['id'],actor_digest='c'*64,session_digest='d'*64)
        self.o.authorize(str(uuid.uuid4()),plan['id'],epoch,actor_digest='c'*64,session_digest='d'*64,
            confirmation='AUTHORIZE ORIGINAL COMPENSATION')
        restarted=type(self.workflow)(self.f.f.driver)
        self.assertEqual(restarted.run_next()['status'],'succeeded')
        self.assertEqual((self.f.f.n.starts,self.f.f.creates,self.f.f.starts),(1,1,1))

    def test_rpc_refuses_writes_without_configured_workflow(self):
        agent=self.agent()
        agent._upgrade_workflow=None
        source=self.f.f.n.f
        with self.assertRaises(ValueError):
            agent.dispatch('application_compensation_propose',{
                'actor_digest':'c'*64,'session_digest':'d'*64,'request_key':str(uuid.uuid4()),
                'original_id':source.failed['id'],'deployment_id':source.deployment,
                'expected_epoch':source.failed['epoch'],'confirmation':'COMPENSATE ORIGINAL UPGRADE'})
        self.assertEqual((self.f.f.creates,self.f.f.starts,self.f.f.n.starts),(0,0,0))


if __name__=='__main__':unittest.main()
