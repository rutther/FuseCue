"""Actual queue/default Agent authorization stops the next worker effect.

Ordinary-install lineage and runtime backend are synthetic. The authorizer,
Root registry, grant revocation, queue and maintenance journal are unpatched.
"""
from dataclasses import replace
import json
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
import uuid

import test_application_versions as versions_fixture
import test_upgrade_catalog as catalog_fixture
from tools.service_deployer.agent import DeploymentAgent
from tools.service_deployer.backup_state import MaintenanceStore


class UpgradeAuthorityWorkerTests(unittest.TestCase):
    def setUp(self):
        self.v=versions_fixture.ApplicationVersionsTests()
        self.v.setUp();self.addCleanup(self.v.doCleanups)
        self.c=catalog_fixture.UpgradeCatalogTests()
        self.c.setUp();self.addCleanup(self.c.doCleanups)
        self.v.base=replace(self.v.base,restore_id=None,deployment_id='ordinary-business',
            business_instance_id='ordinary-business',release_digest=self.c.before.digest,
            image_id=self.c.runtimes[self.c.before.digest].image_id)
        self.head=self.v.seed()
        MaintenanceStore(self.v.store)
        with self.v.store._write() as db:
            db.execute("INSERT INTO operation(id,request_key,fingerprint,plan,status,phase,updated_at) VALUES(?,?,?,?,'succeeded','health',?)",
                [self.v.base.installation_id,'authority-worker-source','a'*64,
                 json.dumps({'instance_id':self.v.base.business_instance_id}),time.time()])
        self.backend=Mock()
        self.agent=DeploymentAgent(self.v.coordinator,{},restore_adapter=object(),
            upgrade_catalog=self.c.catalog,upgrade_adapter=self.backend)
        self.agent._restore_requests=SimpleNamespace()
        self.queue=self.agent.application_upgrades
        self.hints={'actor_hint':'a'*64,'session_hint':'b'*64}
        self.ticket=self.queue.authority.issue({'deployment_id':self.v.base.deployment_id,
            'head_fingerprint':self.head['fingerprint'],'source_release':self.v.base.release_digest,
            'target_release':self.c.after.digest,'original_id':None,'actions':['upgrade','inspect','continue']})
        self.binding=self.agent.dispatch('upgrade_authority_redeem',{'token':self.ticket['token'],**self.hints},peer_uid=1000)

    def submit(self):
        return self.queue.submit(str(uuid.uuid4()),self.v.base.deployment_id,self.c.after.digest,self.head['fingerprint'],
            actor_digest=self.binding['actor_digest'],session_digest=self.binding['session_digest'],
            confirmation='UPGRADE APPLICATION ONLY')

    def revoke(self):
        return self.agent.dispatch('upgrade_authority_revoke_session',self.hints,peer_uid=1000)

    def test_revoked_queued_request_never_enters_backend(self):
        submitted=self.submit()
        self.revoke()
        result=self.queue.run_next()
        self.assertEqual(result['id'],submitted['id'])
        self.assertEqual(result['status'],'failed')
        self.backend.execute.assert_not_called()
        self.assertEqual(self.v.versions.head(self.v.base.deployment_id),self.head)

    def test_revocation_after_claim_stops_next_resource_intent_and_effect(self):
        submitted=self.submit()
        effect=Mock()
        def execute(execution):
            execution.begin()
            self.revoke()
            execution.intent('old_application',{'container_id':self.v.base.container_id,'image_id':self.v.base.image_id})
            effect('stop-original-application')
        self.backend.execute.side_effect=execute
        result=self.queue.run_next()
        self.assertEqual(result['id'],submitted['id'])
        self.assertEqual(result['status'],'needs_recovery')
        effect.assert_not_called()
        with self.queue.store._write() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM application_upgrade_step WHERE request_id=?',
                [submitted['id']]).fetchone()[0],0)
        self.assertEqual(self.v.versions.head(self.v.base.deployment_id),self.head)
        self.assertIsNone(self.queue.run_next())
