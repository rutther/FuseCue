"""Private root version history/CAS; runtime/PG facts need separate observation."""
from dataclasses import asdict,replace
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock
import uuid

from cryptography.fernet import Fernet
from tools.service_deployer.coordinator import InstallCoordinator
from tools.service_deployer.state import InstallStore,InstallConflict
from tools.service_deployer.upgrade_contract import ReleaseTransition


class ApplicationVersionsTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('tools.service_deployer.application_versions'),
            'An upgrade must append current-version evidence instead of overwriting the original restore receipt')
        from tools.service_deployer.application_versions import ApplicationVersion,ApplicationVersions
        self.Version,self.Store=ApplicationVersion,ApplicationVersions
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.store=InstallStore(Path(self.tmp.name)/'control')
        self.coordinator=InstallCoordinator(self.store,Mock(),{},Fernet.generate_key(),Mock())
        self.versions=self.Store(self.coordinator)
        application=str(uuid.uuid4())
        self.base=self.Version(deployment_id='original-restored-slot',business_instance_id='original-business',
            installation_id=str(uuid.uuid4()),restore_id=str(uuid.uuid4()),application_request_id=application,
            generation_id=application,sequence=0,release_digest='a'*64,image_id='sha256:'+'b'*64,
            network_id='c'*64,container_id='d'*64,loopback_port=19071,pg_epoch=1,root_epoch=3,
            environment_hash='e'*64,origin_hash='f'*64,previous_hash=None,transition_hash=None)
        self.validate=Mock()

    def seed(self):
        with self.coordinator.exclusive_operation() as permit:
            return self.versions.seed(self.base,permit=permit,validate=self.validate)

    def advance(self,head=None,*,mode='upgrade'):
        head=head or self.versions.head(self.base.deployment_id)
        current=self.Version(**head['version'])
        transition=ReleaseTransition(str(uuid.uuid4()),current.installation_id,current.business_instance_id,
            current.release_digest,'1'*64 if mode=='upgrade' else self.base.release_digest,
            current.pg_epoch,current.pg_epoch+1,'2'*64,'3'*64,mode,None if mode=='upgrade' else current.generation_id)
        target=replace(current,sequence=current.sequence+1,generation_id=transition.request_id,
            release_digest=transition.to_release,image_id='sha256:'+('4' if mode=='upgrade' else 'b')*64,
            container_id=('5' if mode=='upgrade' else '6')*64,pg_epoch=transition.to_epoch,
            root_epoch=current.root_epoch+1,previous_hash=head['fingerprint'],
            transition_hash=hashlib.sha256(transition.document()).hexdigest())
        receipt={'request_id':transition.request_id,'installation_id':transition.installation_id,
            'instance_id':transition.instance_id,'release_digest':transition.to_release,
            'epoch':transition.to_epoch,'fingerprint':target.transition_hash,'replayed':False}
        health={'status':'ready','instance_id':target.business_instance_id,'release_digest':target.release_digest}
        return target,transition,receipt,health

    def commit(self,target,transition,receipt,health,*,expected=None,validate=None):
        with self.coordinator.exclusive_operation() as permit:
            return self.versions.append(target,transition,receipt,health,
                expected_head=expected or target.previous_hash,permit=permit,validate=validate or self.validate)

    def test_original_enrollment_is_idempotent_and_does_not_mutate_installation_history(self):
        self.assertIsNone(self.versions.head(self.base.deployment_id))
        first=self.seed();self.assertEqual(self.seed(),first)
        self.assertEqual(self.versions.history(self.base.deployment_id),[first])
        self.assertEqual(self.store.completed(),None)
        self.assertEqual(self.versions.head(self.base.deployment_id),first)
        with self.assertRaises(InstallConflict):
            with self.coordinator.exclusive_operation() as permit:
                self.versions.seed(replace(self.base,container_id='9'*64),permit=permit,validate=self.validate)

    def test_append_and_restart_read_the_new_head_but_preserve_original_receipt(self):
        initial=self.seed();target,transition,receipt,health=self.advance(initial)
        updated=self.commit(target,transition,receipt,health)
        reopened=self.Store(self.coordinator)
        self.assertEqual(reopened.head(self.base.deployment_id),updated)
        self.assertEqual(reopened.history(self.base.deployment_id)[0],initial)
        self.assertEqual(updated['version']['sequence'],1)
        self.assertEqual(self.commit(target,transition,{**receipt,'replayed':True},health),updated)
        with self.assertRaises(InstallConflict):self.seed()

    def test_old_head_wrong_receipt_health_or_origin_cannot_publish(self):
        initial=self.seed();target,transition,receipt,health=self.advance(initial)
        variants=[(replace(target,network_id='8'*64),transition,receipt,health),
            (replace(target,origin_hash='8'*64),transition,receipt,health),
            (replace(target,application_request_id=str(uuid.uuid4())),transition,receipt,health),
            (target,transition,{**receipt,'epoch':True},health),
            (target,transition,{**receipt,'fingerprint':'8'*64},health),
            (target,transition,receipt,{**health,'release_digest':'8'*64})]
        for arguments in variants:
            with self.subTest(changed=type(arguments[0]).__name__),self.assertRaises(ValueError):self.commit(*arguments)
            self.assertEqual(self.versions.head(self.base.deployment_id),initial)
        newer=self.commit(target,transition,receipt,health)
        stale_target,stale_transition,stale_receipt,stale_health=self.advance(initial)
        with self.assertRaises(InstallConflict):self.commit(stale_target,stale_transition,stale_receipt,stale_health)
        self.assertEqual(self.versions.head(self.base.deployment_id),newer)

    def test_explicit_rollback_adds_history_instead_of_repointing_to_an_old_generation(self):
        initial=self.seed();self.commit(*self.advance(initial))
        forward=self.versions.head(self.base.deployment_id)
        rolled=self.commit(*self.advance(forward,mode='rollback'))
        self.assertEqual(rolled['version']['release_digest'],self.base.release_digest)
        self.assertEqual(rolled['version']['pg_epoch'],3)
        self.assertEqual(rolled['version']['sequence'],2)
        self.assertNotEqual(rolled['version']['container_id'],self.base.container_id)
        self.assertEqual(self.versions.history(self.base.deployment_id)[0],initial)
        # The original completed forward request cannot reclaim the head.
        with self.assertRaises(InstallConflict):self.commit(*self.advance(initial))

    def test_root_authority_same_transaction_cas_and_validation_failure(self):
        with self.assertRaises(ValueError):self.versions.seed(self.base,permit=None,validate=self.validate)
        self.seed();target,transition,receipt,health=self.advance()
        def revoked(db,version):raise InstallConflict('current authority revoked')
        with self.assertRaises(InstallConflict):self.commit(target,transition,receipt,health,validate=revoked)
        self.assertEqual(len(self.versions.history(self.base.deployment_id)),1)
        with self.store._write() as db:
            db.execute("""CREATE TRIGGER synthetic_head_failure BEFORE UPDATE ON application_version_head
                BEGIN SELECT RAISE(ABORT,'synthetic persistence failure'); END""")
        with self.assertRaises(ValueError):self.commit(target,transition,receipt,health)
        self.assertEqual(len(self.versions.history(self.base.deployment_id)),1)
        with self.store._write() as db:db.execute('DROP TRIGGER synthetic_head_failure')

    def test_tampered_history_or_replayed_old_head_is_not_adopted(self):
        initial=self.seed();self.commit(*self.advance(initial))
        with self.store._write() as db:
            db.execute('UPDATE application_version SET document=? WHERE deployment_id=? AND sequence=0',
                [json.dumps({**asdict(self.base),'container_id':'9'*64}),self.base.deployment_id])
        with self.assertRaises(InstallConflict):self.versions.head(self.base.deployment_id)

    def test_closed_version_rejects_bad_types_ids_ports_and_secret_fields(self):
        for changes in ({'sequence':True},{'pg_epoch':True},{'root_epoch':0},{'loopback_port':80},
                {'generation_id':'not-uuid'},{'image_id':'app:latest'},{'environment_hash':'password'},
                {'container_id':'bad'},{'deployment_id':'unsafe;value'},{'sequence':1}):
            with self.subTest(changes=list(changes)),self.assertRaises(ValueError):self.Version(**{**asdict(self.base),**changes})
        with self.assertRaises(TypeError):self.Version(**{**asdict(self.base),'password':'private-canary'})

    def test_replaying_an_authentic_but_older_head_does_not_hide_later_generations(self):
        initial=self.seed()
        with self.store._write() as db:
            old=tuple(db.execute('SELECT * FROM application_version_head').fetchone())
        self.commit(*self.advance(initial))
        with self.store._write() as db:
            db.execute('UPDATE application_version_head SET sequence=?,fingerprint=?,authentication=? WHERE deployment_id=?',
                [old[1],old[2],old[3],old[0]])
        with self.assertRaises(InstallConflict):self.versions.head(self.base.deployment_id)

    def test_original_installation_without_a_restore_uses_its_real_business_deployment(self):
        original=replace(self.base,restore_id=None,deployment_id=self.base.business_instance_id)
        with self.coordinator.exclusive_operation() as permit:
            head=self.versions.seed(original,permit=permit,validate=self.validate)
        self.assertIsNone(head['version']['restore_id'])
        self.assertEqual(head['version']['deployment_id'],head['version']['business_instance_id'])
        with self.assertRaises(ValueError):replace(self.base,deployment_id=self.base.business_instance_id)
