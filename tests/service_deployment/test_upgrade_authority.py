"""Root-issued maintenance scope, real registry/revocation, no mocked authorizer."""
from dataclasses import replace
import importlib
import hashlib
import json
import time
from types import SimpleNamespace
import unittest
import uuid

import test_application_versions as fixture


class UpgradeAuthorityTests(unittest.TestCase):
    def test_revoke_ticket_hash_blocks_a_late_unbound_redemption(self):
        ticket=self.authority.issue(self.scope)
        digest=hashlib.sha256(ticket['token'].encode()).hexdigest()
        result=self.authority.revoke_client_session(client_uid=1000,actor_hint='a'*64,
            session_hint='b'*64,ticket_hashes=[digest])
        self.assertEqual(result,{'state':'revoked','count':1})
        with self.assertRaises(PermissionError):
            self.authority.redeem(ticket['token'],client_uid=1000,actor_hint='a'*64,session_hint='b'*64)

    def test_hash_revocation_excludes_new_ticket_and_another_peer(self):
        old,bound=self.grant()
        fresh,new_binding=self.grant()
        other=self.authority.issue(self.scope)
        foreign=self.authority.redeem(other['token'],client_uid=1001,actor_hint='a'*64,session_hint='b'*64)
        hashes=[hashlib.sha256(t['token'].encode()).hexdigest() for t in (old,other)]
        self.assertEqual(self.authority.revoke_client_session(client_uid=1000,actor_hint='a'*64,
            session_hint='b'*64,ticket_hashes=hashes),{'state':'revoked','count':1})
        with self.assertRaises(PermissionError):self.require(bound)
        self.require(new_binding);self.require(foreign)
        self.assertEqual(self.authority.revoke_client_session(client_uid=1000,actor_hint='a'*64,
            session_hint='b'*64,ticket_hashes=hashes),{'state':'revoked','count':0})

    def test_invalid_hash_batch_has_no_revocation_side_effect(self):
        _,bound=self.grant()
        for hashes in ('a'*64,['not-a-digest'],['a'*64]*101):
            with self.subTest(kind=type(hashes).__name__),self.assertRaises(ValueError):
                self.authority.revoke_client_session(client_uid=1000,actor_hint='a'*64,
                    session_hint='b'*64,ticket_hashes=hashes)
            self.require(bound)

    def setUp(self):
        self.f=fixture.ApplicationVersionsTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.authority=importlib.import_module('tools.service_deployer.upgrade_authority').UpgradeAuthority(self.f.coordinator)
        self.version=self.f.base
        self.scope={'deployment_id':self.version.deployment_id,
                    'head_fingerprint':self.f.versions._fingerprint(self.version),
                    'source_release':self.version.release_digest,'target_release':'b'*64,
                    'original_id':None,'actions':['upgrade','cleanup']}

    def grant(self):
        issued=self.authority.issue(self.scope)
        bound=self.authority.redeem(issued['token'],client_uid=1000,actor_hint='a'*64,session_hint='b'*64)
        return issued,bound

    def require(self,bound,version=None):
        with self.f.store._write() as db:
            return self.authority.require_binding(db,version or self.version,bound['actor_digest'],bound['session_digest'])

    def test_unregistered_digests_do_not_grant_authority(self):
        with self.assertRaises(PermissionError):
            self.require({'actor_digest':'a'*64,'session_digest':'b'*64})

    def test_root_ticket_redeems_once_for_one_client_and_never_stores_raw_ticket(self):
        issued,bound=self.grant()
        self.require(bound)
        self.assertEqual(self.authority.redeem(issued['token'],client_uid=1000,actor_hint='a'*64,session_hint='b'*64),bound)
        with self.assertRaises(PermissionError):
            self.authority.redeem(issued['token'],client_uid=1001,actor_hint='a'*64,session_hint='b'*64)
        for hints in ({'actor_hint':'c'*64,'session_hint':'b'*64},{'actor_hint':'a'*64,'session_hint':'c'*64}):
            with self.assertRaises(PermissionError):self.authority.redeem(issued['token'],client_uid=1000,**hints)
        with self.f.store._write() as db:
            rows=[dict(row) for row in db.execute('SELECT * FROM upgrade_authority_grant')]
        self.assertNotIn(issued['token'],json.dumps(rows))

    def test_actual_revocation_blocks_next_check_and_new_grant_does_not_revive_old_binding(self):
        issued,old=self.grant()
        self.require(old)
        self.authority.revoke(issued['id'])
        _,new=self.grant()
        self.require(new)
        self.assertNotEqual(old['session_digest'],new['session_digest'])
        with self.assertRaises(PermissionError):self.require(old)

    def test_expiry_and_other_deployment_or_head_are_rejected(self):
        issued,bound=self.grant()
        from unittest.mock import patch
        with patch('tools.service_deployer.upgrade_authority.time.time',return_value=issued['expires_at']):
            with self.assertRaises(PermissionError):self.require(bound)
        for version in (replace(self.version,deployment_id='another-slot'),replace(self.version,pg_epoch=99)):
            with self.subTest(version=version),self.assertRaises(PermissionError):self.require(bound,version)

    def test_closed_scope_checks_target_and_action_and_authenticates_revocation(self):
        issued,bound=self.grant()
        with self.f.store._write() as db:
            self.authority.require_intent(db,self.version,bound['actor_digest'],bound['session_digest'],
                                          action='upgrade',target_release='b'*64)
            with self.assertRaises(PermissionError):
                self.authority.require_intent(db,self.version,bound['actor_digest'],bound['session_digest'],
                                              action='compensate',target_release='b'*64)
            with self.assertRaises(PermissionError):
                self.authority.require_intent(db,self.version,bound['actor_digest'],bound['session_digest'],
                                              action='upgrade',target_release='c'*64)
            db.execute("UPDATE upgrade_authority_grant SET state_doc=? WHERE id=?",[json.dumps({'state':'bound'}),issued['id']])
        with self.assertRaises(PermissionError):self.require(bound)

    def test_only_bound_operation_can_use_its_published_child_for_cleanup(self):
        _,bound=self.grant()
        operation=str(uuid.uuid4())
        child=replace(self.version,generation_id=operation,sequence=self.version.sequence+1,
                      release_digest='b'*64,previous_hash=self.scope['head_fingerprint'],transition_hash='d'*64)
        with self.assertRaises(PermissionError):self.require(bound,child)
        with self.f.store._write() as db:
            self.authority.bind_operation(db,self.version,bound['actor_digest'],bound['session_digest'],operation,
                                          action='upgrade',target_release='b'*64)
        self.require(bound,child)
        with self.assertRaises(PermissionError):self.require(bound,replace(child,generation_id=str(uuid.uuid4())))
        grandchild=replace(child,generation_id=str(uuid.uuid4()),sequence=child.sequence+1,
                           previous_hash=self.f.versions._fingerprint(child))
        with self.f.store._write() as db:
            self.authority.bind_operation(db,self.version,bound['actor_digest'],bound['session_digest'],grandchild.generation_id,
                                          action='upgrade',target_release='b'*64)
        with self.assertRaises(PermissionError):self.require(bound,grandchild)
        _,new=self.grant()
        with self.assertRaises(PermissionError):self.require(new,child)

    def test_production_agent_callback_checks_real_root_revocation_without_patch(self):
        import test_application_upgrade_requests as requests_fixture
        from tools.service_deployer.agent import DeploymentAgent
        f=requests_fixture.ApplicationUpgradeRequestTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        agent=DeploymentAgent(f.v.coordinator,{},restore_adapter=object(),upgrade_catalog=f.c.catalog)
        agent._restore_requests=SimpleNamespace()
        version=replace(f.v.base,restore_id=None)
        with f.queue.store._write() as db:
            db.execute("INSERT INTO operation(id,request_key,fingerprint,plan,status,phase,updated_at) VALUES(?,?,?,?,'succeeded','health',?)",
                       [version.installation_id,'authority-fixture','a'*64,json.dumps({'instance_id':version.business_instance_id}),time.time()])
        queue=agent.application_upgrades
        authority=queue.authority
        scope={**self.scope,'deployment_id':version.deployment_id,
               'head_fingerprint':queue.versions._fingerprint(version),'source_release':version.release_digest}
        issued=authority.issue(scope)
        binding=authority.redeem(issued['token'],client_uid=1000,actor_hint='a'*64,session_hint='b'*64)
        with queue.store._write() as db:
            queue.authorize(db,version,binding['actor_digest'],binding['session_digest'],write=True)
        authority.revoke(issued['id'])
        with queue.store._write() as db,self.assertRaises(PermissionError):
            queue.authorize(db,version,binding['actor_digest'],binding['session_digest'],write=True)

    def test_client_revokes_only_its_root_binding(self):
        issued,bound=self.grant()
        values={'client_uid':1000,'actor_hint':'a'*64,'session_hint':'b'*64}
        self.assertEqual(self.authority.binding(issued['id'],**values),bound)
        for changed in ({**values,'client_uid':1001},{**values,'session_hint':'c'*64}):
            with self.assertRaises(PermissionError):self.authority.revoke_client(issued['id'],**changed)
        self.require(bound)
        self.authority.revoke_client(issued['id'],**values)
        with self.assertRaises(PermissionError):self.require(bound)
        self.authority.revoke_client(issued['id'],**values)

    def test_session_revoke_covers_unknown_receipt_and_only_exact_peer_and_hints(self):
        _,bound=self.grant()
        other_ticket=self.authority.issue(self.scope)
        other=self.authority.redeem(other_ticket['token'],client_uid=1001,actor_hint='a'*64,session_hint='b'*64)
        self.assertEqual(self.authority.revoke_client_session(client_uid=1000,actor_hint='a'*64,
            session_hint='c'*64),{'state':'revoked','count':0})
        self.require(bound)
        self.assertEqual(self.authority.revoke_client_session(client_uid=1000,actor_hint='a'*64,
            session_hint='b'*64),{'state':'revoked','count':1})
        self.require(other)
        with self.assertRaises(PermissionError):self.require(bound)

    def test_rpc_binding_requires_authenticated_peer_and_has_no_issuing_method(self):
        from tools.service_deployer.agent import DeploymentAgent
        import test_application_upgrade_requests as request_fixture
        f=request_fixture.ApplicationUpgradeRequestTests()
        f.setUp();self.addCleanup(f.doCleanups)
        agent=DeploymentAgent(f.v.coordinator,{},upgrade_catalog=f.c.catalog)
        agent._application_upgrades=f.queue
        f.queue.authority=type(self.authority)(f.v.coordinator)
        issued=f.queue.authority.issue({**self.scope,'deployment_id':f.v.base.deployment_id,
                                       'head_fingerprint':f.head['fingerprint'],'source_release':f.v.base.release_digest})
        values={'token':issued['token'],'actor_hint':'a'*64,'session_hint':'b'*64}
        with self.assertRaises(PermissionError):agent.dispatch('upgrade_authority_redeem',values)
        bound=agent.dispatch('upgrade_authority_redeem',values,peer_uid=1000)
        with self.assertRaises(ValueError):
            agent.dispatch('upgrade_authority_redeem',{**values,'client_uid':1001},peer_uid=1000)
        with self.assertRaises(ValueError):agent.dispatch('upgrade_authority_issue',{},peer_uid=1000)
        for invalid in (None,'a'*64):
            with self.assertRaises(ValueError):
                agent.dispatch('upgrade_authority_revoke_session',{
                    'actor_hint':'a'*64,'session_hint':'b'*64,'ticket_hashes':invalid},peer_uid=1000)
        late=f.queue.authority.issue({**self.scope,'deployment_id':f.v.base.deployment_id,
                                     'head_fingerprint':f.head['fingerprint'],'source_release':f.v.base.release_digest})
        result=agent.dispatch('upgrade_authority_revoke_session',{'actor_hint':'a'*64,'session_hint':'b'*64,
            'ticket_hashes':[hashlib.sha256(late['token'].encode()).hexdigest()]},peer_uid=1000)
        self.assertEqual(result,{'state':'revoked','count':1})
        with self.assertRaises(PermissionError):
            agent.dispatch('upgrade_authority_redeem',{**values,'token':late['token']},peer_uid=1000)
        agent.dispatch('upgrade_authority_revoke',{'grant_id':issued['id'],'actor_hint':'a'*64,'session_hint':'b'*64},peer_uid=1000)
        with f.queue.store._write() as db,self.assertRaises(PermissionError):
            f.queue.authority.require_binding(db,f.v.base,bound['actor_digest'],bound['session_digest'])


if __name__=='__main__':unittest.main()
