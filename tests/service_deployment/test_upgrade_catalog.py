"""Admission binds signed source, runtime and current application; no execution."""
from dataclasses import replace
import importlib.util
import json
import unittest

import test_upgrade_contract as source_fixture
import test_runtime_release as runtime_fixture
from tools.service_deployer.release import release_document,verify_release
from tools.service_deployer.runtime_release import runtime_document,verify_runtime,DOMAIN
from tools.service_deployer.signatures import verify_ed25519

# This dev26 fixture deliberately models the legacy committed-only driver.
# New capabilities need their own files and tests; never inherit a future tip.
LEGACY_UPGRADE_CAPABILITIES=('pg-install-fence-v1','pg-install-receipt-v1','pg-backup-client-v1',
    'restore-local-activation-v1','service-compatible-upgrade-v1')


class UpgradeCatalogTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('tools.service_deployer.upgrade_catalog'),
            'The UI must select administrator-approved source/runtime pairs, never arbitrary images')
        from tools.service_deployer.upgrade_catalog import ApprovedServiceRuntimes
        self.Catalog=ApprovedServiceRuntimes
        self.f=source_fixture.UpgradeContractTests('test_cookie_only_change_is_compatible_and_contract_is_stable')
        self.f.setUp();self.addCleanup(self.f.doCleanups)
        for name in ('identity/management/commands/install_step.py','tools/service_deployer/installation_fence.py',
                'identity/install_review.py','identity/management/commands/provision_database.py','tools/service_deployer/postgres.py',
                'tools/service_deployer/pg_client.py','service/backup.py','identity/management/commands/service_backup.py',
                'tools/service_deployer/backup_archive.py','tools/service_deployer/backup_state.py',
                'identity/migrations/0004_mediavolume_maintenance_id.py','identity/management/commands/service_upgrade.py',
                'tools/service_deployer/upgrade_contract.py','tools/service_deployer/release_transition.py'):
            self.f.files[name]='# trusted fixture contract, never executed\n'
        if 'service-native-state-inspection-v1' in LEGACY_UPGRADE_CAPABILITIES:
            self.f.files['tools/service_deployer/transition_state.py']='# signed fixed state parser fixture, never executed\n'
        self.before=self.f.signed('catalog-before','0.1.24')
        self.after=self.f.signed('catalog-after','0.1.26',{'manage.py':'# new entry\n'})
        document=release_document(self.after.root,version='0.1.26',required_bytes=65536,capabilities=LEGACY_UPGRADE_CAPABILITIES)
        self.after=verify_release(self.after.root,document,self.f.key.sign(b'SiteOS.Service.Release.v1\0'+document),self.f.public)
        self.runtimes={release.digest:self.runtime(release) for release in (self.before,self.after)}
        self.releases={release.digest:release for release in (self.before,self.after)}
        self.catalog=self.Catalog(self.releases,self.runtimes)

    def runtime(self,source):
        f=runtime_fixture.RuntimeReleaseTests('test_oci_compatibility_manifest_must_reference_same_untagged_image')
        f.setUp();self.addCleanup(f.doCleanups)
        f.labels['siteos.conversations.source']=source.digest
        f.make_archive()
        document=runtime_document(f.archive,image_id=f.image_id,version=source.version,
            source_digest=source.digest,bundle_digest=f.labels['siteos.conversations.bundle'],recipe_digest=f.labels['siteos.conversations.recipe'])
        return verify_runtime(f.archive,document,f.key.sign(DOMAIN+document),f.public,verifier=verify_ed25519)

    def test_admission_and_public_catalog_bind_current_release_image_and_fixed_driver(self):
        approved=self.catalog.approve(self.before.digest,self.runtimes[self.before.digest].image_id,self.after.digest)
        self.assertEqual(approved.from_release,self.before.digest)
        self.assertEqual(approved.to_runtime,self.runtimes[self.after.digest].digest)
        self.assertEqual(self.catalog.driver(approved),(self.after,self.runtimes[self.after.digest]))
        entries=self.catalog.available(self.before.digest,self.runtimes[self.before.digest].image_id)
        self.assertEqual([row['release_digest'] for row in entries],[self.after.digest])
        self.assertNotIn(str(self.after.root),str(entries))
        self.assertNotIn('runtime.tar',str(entries))
        self.assertEqual(self.catalog.revalidate(approved),approved)

    def test_rollback_is_explicit_and_uses_current_capable_driver_with_old_target_runtime(self):
        with self.assertRaises(ValueError):self.catalog.approve(self.after.digest,self.runtimes[self.after.digest].image_id,self.before.digest)
        approval=self.catalog.approve(self.after.digest,self.runtimes[self.after.digest].image_id,self.before.digest,mode='rollback')
        self.assertEqual(self.catalog.driver(approval),(self.after,self.runtimes[self.after.digest]))
        self.assertEqual(self.catalog.target(approval),(self.before,self.runtimes[self.before.digest]))

    def test_unregistered_digest_wrong_current_image_and_mismatched_runtime_do_not_admit(self):
        for target,image in (('f'*64,self.runtimes[self.before.digest].image_id),
                (self.after.digest,'sha256:'+'f'*64),(self.before.digest,self.runtimes[self.before.digest].image_id)):
            with self.assertRaises(ValueError):self.catalog.approve(self.before.digest,image,target)
        altered={**self.runtimes,self.after.digest:replace(self.runtimes[self.after.digest],source_digest=self.before.digest)}
        with self.assertRaises(ValueError):self.Catalog(self.releases,altered)
        with self.assertRaises(ValueError):self.Catalog(self.releases,{})

    def test_changed_source_or_runtime_is_refused_before_any_stop_or_job(self):
        approval=self.catalog.approve(self.before.digest,self.runtimes[self.before.digest].image_id,self.after.digest)
        self.runtimes[self.after.digest].archive.write_bytes(b'changed runtime')
        with self.assertRaises(ValueError):self.catalog.revalidate(approval)
        (self.before.root/'identity/models.py').write_text('# changed source')
        with self.assertRaises(ValueError):self.catalog.approve(self.before.digest,self.runtimes[self.before.digest].image_id,self.after.digest)

    def test_approval_document_is_closed_and_cannot_be_rebound_to_another_runtime(self):
        approval=self.catalog.approve(self.before.digest,self.runtimes[self.before.digest].image_id,self.after.digest)
        from tools.service_deployer.upgrade_catalog import parse_approval
        self.assertEqual(parse_approval(approval.document()),approval)
        value=json.loads(approval.document())
        for body in (json.dumps({**value,'path':'/unapproved'}),'{}','{"mode":"upgrade","mode":"rollback"}'):
            with self.assertRaises(ValueError):parse_approval(body)
        with self.assertRaises(ValueError):self.catalog.revalidate(replace(approval,to_runtime='f'*64))
