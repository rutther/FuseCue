"""Upgrade and backup share the real host ledger, bound to the durable worker."""
import dataclasses
import importlib.util
from pathlib import Path
import secrets
import unittest
from unittest.mock import patch
import uuid

import test_application_upgrade_requests as fixture
from tools.service_deployer.capacity import CapacityLedger,PHASES
from tools.service_deployer.storage import StorageRegistry

MB=1024**2


class UpgradeCapacityTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('tools.service_deployer.upgrade_capacity'),
            'The fixed upgrade backup must reserve its full future peak in the existing shared ledger')
        from tools.service_deployer.upgrade_capacity import UpgradeCapacity
        self.Capacity=UpgradeCapacity
        self.f=fixture.ApplicationUpgradeRequestTests('test_worker_publishes_new_generation_and_terminal_state_atomically')
        self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.root=self.f.v.store.root
        self.ledger=CapacityLedger(self.root/'shared-upgrade-capacity','owned-upgrade-host',boot_id=str(uuid.uuid4()))
        self.f.v.coordinator.capacity=self.ledger
        roots={'control':self.root,'ledger':self.ledger.root}
        for key in ('database','temporary','backup'):
            path=self.root/key;path.mkdir();roots[key]=path
        self.registry=StorageRegistry(self.f.v.base.deployment_id,roots)
        self.policy={'max_backup_bytes':64*MB,'database_peak_bytes':64*MB,'temporary_peak_bytes':64*MB,
            'control_peak_bytes':8*MB,'basis':'Explicit conservative synthetic upgrade envelope'}
        self.free=900*MB;self.inodes=1000000
        discover=StorageRegistry.discover
        def sampled(registry,key):return dataclasses.replace(discover(registry,key),free_bytes=self.free,
            available_inodes=self.inodes)
        self.enterContext(patch.object(StorageRegistry,'discover',sampled))
        self.capacity=self.Capacity(self.f.v.coordinator,self.policy)

    def test_shared_same_disk_reservations_and_inode_shortage_reject_before_backup(self):
        other=StorageRegistry('other-install',{'backup':self.root/'backup'})
        self.ledger.reserve(other,str(uuid.uuid4()),1,secrets.token_hex(32),
            {phase:({'backup':{'bytes':400*MB,'inodes':1}} if phase=='provision' else {}) for phase in PHASES})
        self.f.submit()
        def denied(execution):
            execution.begin()
            with self.assertRaises(ValueError):self.capacity.reserve(execution,self.registry)
            self.assertEqual(self.ledger.summary()['active_operations'],1)
            raise ValueError('no admitted backup')
        self.f.backend.execute.side_effect=denied
        self.assertEqual(self.f.queue.run_next()['status'],'needs_recovery')
        with self.f.v.store._write() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM application_upgrade_step').fetchone()[0],0)

    def test_peak_survives_unknown_result_and_old_worker_cannot_release_it(self):
        self.f.submit();retained=[]
        def unknown(execution):
            execution.begin();hold=self.capacity.reserve(execution,self.registry);retained.append(hold)
            hold.check();self.assertEqual(len(hold.binding_hash),64)
            self.assertGreater(self.ledger.summary()['reserved_bytes'],500*MB)
            self.f.queue.interrupt_running()
            with self.assertRaises(ValueError):hold.complete()
            raise OSError('original backup result unknown')
        self.f.backend.execute.side_effect=unknown
        self.assertEqual(self.f.queue.run_next()['status'],'needs_recovery')
        self.assertEqual(self.ledger.summary()['active_operations'],1)
        self.assertNotEqual(retained[0].binding_hash,retained[0].grant.token,
            'The backup contract gets a fingerprint, never the capacity grant capability')
        with self.assertRaises(ValueError):retained[0].complete()

    def test_published_current_head_can_release_only_its_own_original_peak(self):
        self.f.submit()
        def completed(execution):
            execution.begin();hold=self.capacity.reserve(execution,self.registry)
            self.f.complete(execution)
            self.free=20*MB # Written bytes now count in physical free, not a new admission.
            hold.complete()
        self.f.backend.execute.side_effect=completed
        self.assertEqual(self.f.queue.run_next()['status'],'succeeded')
        self.assertEqual(self.ledger.summary()['active_operations'],0)

    def test_missing_policy_ledger_unclaimed_worker_or_changed_mount_is_rejected(self):
        for policy in ({},{**self.policy,'command':'unapproved'},{**self.policy,'max_backup_bytes':True}):
            with self.assertRaises(ValueError):self.Capacity(self.f.v.coordinator,policy)
        self.f.submit()
        def run(execution):
            with self.assertRaises(ValueError):self.capacity.reserve(execution,self.registry)
            execution.begin();self.inodes=10
            with self.assertRaises(ValueError):self.capacity.reserve(execution,self.registry)
            self.inodes=1000000;hold=self.capacity.reserve(execution,self.registry)
            discover=hold.registry.discover
            hold.registry.discover=lambda key:dataclasses.replace(discover(key),mount_id='replaced')
            with self.assertRaises(ValueError):hold.complete()
            raise OSError('retained changed resources')
        self.f.backend.execute.side_effect=run
        self.assertEqual(self.f.queue.run_next()['status'],'needs_recovery')
        self.assertEqual(self.ledger.summary()['active_operations'],1)

    def test_cleanup_revocation_at_original_release_boundary_retains_peak(self):
        self.f.submit();release=self.ledger.complete
        def completed(execution):
            execution.begin();hold=self.capacity.reserve(execution,self.registry);self.f.complete(execution)
            authorize=execution.queue.authorize;revoked=[]
            def authority(*args,**kwargs):
                if revoked:raise PermissionError('cleanup revoked at release')
                return authorize(*args,**kwargs)
            def boundary(*args,**kwargs):
                revoked.append(True);return release(*args,**kwargs)
            with patch.object(execution.queue,'authorize',side_effect=authority):
                with patch.object(self.ledger,'complete',side_effect=boundary):
                    with self.assertRaises(PermissionError):hold.complete()
        self.f.backend.execute.side_effect=completed
        self.assertEqual(self.f.queue.run_next()['status'],'succeeded')
        self.assertEqual(self.ledger.summary()['active_operations'],1)
