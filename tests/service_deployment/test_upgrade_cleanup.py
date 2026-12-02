"""Published upgrades keep a durable cleanup gate; native transport mocked."""
import json
import unittest
from unittest.mock import Mock,patch
import uuid
import test_upgrade_capacity as fixture
from tools.service_deployer.upgrade_capacity import UpgradeCapacity


class UpgradeCleanupTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(callable(getattr(UpgradeCapacity,'finish_published',None)))
        self.f=fixture.UpgradeCapacityTests('test_published_current_head_can_release_only_its_own_original_peak')
        self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.q=self.f.f.queue;self.hold=None;self.original=None

    def publish(self,*,complete=False,lost_release=False,deny_after_publication=False):
        self.original=self.f.f.submit()
        def work(execution):
            execution.begin();self.hold=self.f.capacity.reserve(execution,self.f.registry)
            self.f.f.complete(execution)
            if deny_after_publication:self.q.authorize.side_effect=PermissionError('synthetic revoked after publication')
            if complete:self.hold.complete()
            elif lost_release:
                self.f.ledger.complete(self.hold.grant,self.f.registry)
                raise OSError('lost reply after ledger committed')
            else:raise OSError('interrupted after published version, before release')
        self.q.backend.execute.side_effect=work
        return self.q.run_next()

    def observed(self,version):
        return {'head_fingerprint':self.q.versions.head(version.deployment_id)['fingerprint'],
            'container_id':version.container_id,'release_digest':version.release_digest,
            'native_epoch':version.pg_epoch,'resources_unchanged':True}

    def finish(self,**changes):
        values={'actor_digest':'c'*64,'session_digest':'d'*64,'verify_current':self.observed,**changes}
        with self.q.coordinator.exclusive_operation() as permit:
            return UpgradeCapacity.finish_published(self.q,self.original['id'],self.f.registry,permit=permit,**values)

    def test_success_releases_only_after_publication_and_is_recorded(self):
        done=self.publish(complete=True)
        self.assertEqual(done['status'],'succeeded');self.assertFalse(done['maintenance_pending'])
        self.assertEqual(self.f.ledger.summary()['active_operations'],0)
        row=self.q._record(self.original['id']);document=json.loads(row['capacity_doc'])
        self.assertEqual(document['state'],'released');self.assertNotIn(self.hold.grant.token,row['capacity_doc'])
        self.assertEqual(document['completion']['source'],'original-worker')

    def test_published_but_not_released_is_visible_and_blocks_a_second_upgrade(self):
        done=self.publish();self.assertEqual(done['status'],'succeeded');self.assertTrue(done['maintenance_pending'])
        current=self.q.versions.head(done['deployment_id'])
        catalog=self.q.catalog_for(done['deployment_id'],actor_digest='c'*64,session_digest='d'*64)
        self.assertFalse(catalog['supported']);self.assertTrue(catalog['maintenance_pending'])
        self.assertEqual(self.f.f.submit()['id'],done['id'],'The original key must still read back the published result')
        with self.assertRaises(ValueError):
            self.f.f.submit(request_key=str(uuid.uuid4()),target_release=self.f.f.c.before.digest,
                expected_head=current['fingerprint'],mode='rollback',reverts=done['id'],confirmation='ROLLBACK APPLICATION ONLY')
        self.assertEqual(self.f.ledger.summary()['active_operations'],1)
        self.assertEqual(self.finish()['id'],done['id'])
        self.assertFalse(self.finish()['maintenance_pending'])
        self.assertEqual(self.f.ledger.summary()['active_operations'],0)
        original=self.q._record(done['id']);released=json.loads(original['capacity_doc'])
        self.assertEqual(released['completion']['source'],'authorized-recovery')
        self.assertEqual(released['completion']['actor_hash'],'c'*64)
        self.assertEqual(original['actor_hash'],'a'*64,'Recovery has its own audit instead of rewriting the original actor')

    def test_root_cannot_mark_capacity_released_before_the_host_receipt(self):
        self.publish();row=self.q._record(self.original['id']);document=json.loads(row['capacity_doc'])
        with self.q.coordinator.exclusive_operation() as permit:
            with self.assertRaises(ValueError):self.q._capacity_complete(row['id'],document['capacity_hash'],permit=permit,
                actor_digest='c'*64,session_digest='d'*64,source='authorized-recovery')
        self.assertTrue(self.f.f.get(row['id'])['maintenance_pending'])
        self.assertEqual(self.f.ledger.summary()['active_operations'],1)

    def test_legacy_reader_without_capacity_flag_still_cannot_admit_another_upgrade(self):
        done=self.publish();current=self.q.versions.head(done['deployment_id'])
        # Hide only the new pending flag, leaving the pre-existing root-state
        # admission checks intact as in an older deployment controller.
        with patch.object(self.q,'_maintenance_pending',return_value=False):
            with self.assertRaises(ValueError):self.f.f.submit(request_key=str(uuid.uuid4()),
                target_release=self.f.f.c.before.digest,expected_head=current['fingerprint'],mode='rollback',
                reverts=done['id'],confirmation='ROLLBACK APPLICATION ONLY')

    def test_lost_ledger_reply_is_read_back_without_another_upgrade(self):
        done=self.publish(lost_release=True);self.assertTrue(done['maintenance_pending'])
        self.assertEqual(self.f.ledger.summary()['active_operations'],0)
        before=self.q.versions.head(done['deployment_id'])
        self.assertFalse(self.finish()['maintenance_pending'])
        self.assertEqual(self.q.versions.head(done['deployment_id']),before)
        with self.q.store._write() as db:self.assertEqual(db.execute('SELECT count(*) FROM application_upgrade_request').fetchone()[0],1)

    def test_changed_identity_mount_or_revoked_authority_cannot_release(self):
        self.publish();self.q.authorize.side_effect=ValueError('revoked')
        with self.assertRaises(ValueError):self.finish()
        self.q.authorize.side_effect=None
        with self.assertRaises(ValueError):self.finish(verify_current=lambda version:{**self.observed(version),'native_epoch':99})
        from dataclasses import replace
        discover=self.f.registry.discover
        with patch.object(self.f.registry,'discover',lambda key:replace(discover(key),mount_id='changed')):
            with self.assertRaises(ValueError):self.finish()
        self.assertEqual(self.f.ledger.summary()['active_operations'],1)

    def test_inspect_only_root_grant_cannot_release_host_budget_before_root_rejects_cleanup(self):
        from tools.service_deployer.upgrade_authority import UpgradeAuthority
        self.publish();self.q.authority=UpgradeAuthority(self.q.coordinator)
        head=self.q.versions.head(self.original['deployment_id'])
        issued=self.q.authority.issue({'deployment_id':self.original['deployment_id'],
            'head_fingerprint':head['fingerprint'],'source_release':head['version']['release_digest'],
            'target_release':head['version']['release_digest'],'original_id':self.original['id'],'actions':['inspect']})
        bound=self.q.authority.redeem(issued['token'],client_uid=1000,actor_hint='c'*64,session_hint='d'*64)
        with self.assertRaises(PermissionError):self.finish(**{k:bound[k] for k in ('actor_digest','session_digest')})
        self.assertEqual(self.f.ledger.summary()['active_operations'],1)
        self.assertTrue(self.q._public(self.q._record(self.original['id']))['maintenance_pending'])

    def test_revocation_after_publication_preserves_original_worker_budget(self):
        done=self.publish(complete=True,deny_after_publication=True)
        self.assertEqual(done['status'],'succeeded')
        self.assertTrue(done['maintenance_pending'])
        self.assertEqual(self.f.ledger.summary()['active_operations'],1)

    def test_tampered_signed_capacity_document_is_not_a_cleanup_success(self):
        self.publish()
        with self.q.store._write() as db:
            row=db.execute('SELECT capacity_doc FROM application_upgrade_request WHERE id=?',[self.original['id']]).fetchone()
            doc=json.loads(row[0]);doc['state']='released'
            db.execute('UPDATE application_upgrade_request SET capacity_doc=? WHERE id=?',[json.dumps(doc),self.original['id']])
        with self.assertRaises(ValueError):self.q._record(self.original['id'])
        self.assertEqual(self.f.ledger.summary()['active_operations'],1)
