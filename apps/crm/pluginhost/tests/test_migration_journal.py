import copy

from django.contrib.auth import get_user_model
from django.db import DatabaseError, transaction
from django.test import TestCase

from pluginhost.lifecycle import plan_generation, mark_generation_ready
from pluginhost.generations import GenerationInfo
from pluginhost.migration_protocol import MigrationRejected, store_migration_plan, validate_history, persist_applied_migrations
from pluginhost.models import PluginAppliedMigration
from pluginhost.operations import claim_operation, record_phase, register_artifact, submit_operation
from pluginhost.tests import test_artifacts
from pluginhost.tests.database import SiteSchemaMixin
from pathlib import Path


class MigrationJournalTests(SiteSchemaMixin, TestCase):
    def setUp(self):
        actor = get_user_model().objects.create_superuser('migration-operator', password='isolated-only')
        fixture = test_artifacts.SignedBundleTests()
        fixture.setUp()
        bundle = fixture.verify(fixture.bundle())
        artifact = register_artifact(bundle)
        operation = submit_operation(actor=actor, action='install', plugin_id=bundle.plugin_id, artifact=artifact,
                                     expected_revision=0, idempotency_key='migration-intent')
        self.lease = claim_operation(operation.pk, worker_id='migration-worker')
        self.generation, bundles = plan_generation(self.lease, [], candidate=bundle)
        record_phase(self.lease, 'staging')
        mark_generation_ready(self.lease, GenerationInfo(self.generation.pk, Path('/not-used'), (), bundles, 'f' * 64))
        self.inventory = {'acme_insights': {'plugin_id': bundle.plugin_id, 'files': {'0001_initial': 'a' * 64}}}

    def test_plan_is_persistent_idempotent_and_cannot_be_replaced(self):
        store_migration_plan(self.lease, self.inventory)
        store_migration_plan(self.lease, self.inventory)
        self.generation.refresh_from_db()
        self.assertEqual(self.generation.migration_plan, self.inventory)
        with self.assertRaises(MigrationRejected):
            store_migration_plan(self.lease, {'acme_insights': {'plugin_id': 'acme.insights', 'files': {'0001_initial': 'b' * 64}}})

    def test_unknown_preexisting_history_is_not_adopted_without_this_generations_prior_intent(self):
        applied = {('acme_insights', '0001_initial')}
        with self.assertRaises(MigrationRejected):
            validate_history(self.inventory, applied, can_adopt_planned=False)
        self.assertIsNone(validate_history(self.inventory, applied, can_adopt_planned=True))

    def test_completed_migrations_are_adoptable_after_recording_gap_but_digests_are_sealed(self):
        store_migration_plan(self.lease, self.inventory)
        record_phase(self.lease, 'migrating')
        applied = {('acme_insights', '0001_initial')}
        persist_applied_migrations(self.lease, self.inventory, applied)
        persist_applied_migrations(self.lease, self.inventory, applied)
        self.assertEqual(PluginAppliedMigration.objects.count(), 1)
        altered = copy.deepcopy(self.inventory)
        altered['acme_insights']['files']['0001_initial'] = 'b' * 64
        with self.assertRaises(MigrationRejected):
            validate_history(altered, applied, can_adopt_planned=True)
        changed_owner = copy.deepcopy(self.inventory)
        changed_owner['acme_insights']['plugin_id'] = 'another.plugin'
        with self.assertRaises(MigrationRejected):
            validate_history(changed_owner, applied, can_adopt_planned=True)

    def test_compatible_old_code_may_omit_known_newer_migrations_without_deleting_history(self):
        store_migration_plan(self.lease, self.inventory)
        record_phase(self.lease, 'migrating')
        persist_applied_migrations(self.lease, self.inventory, {('acme_insights', '0001_initial')})
        older = {'acme_insights': {'plugin_id': 'acme.insights', 'files': {}}}
        self.assertIsNone(validate_history(older, {('acme_insights', '0001_initial')}, can_adopt_planned=False))

    def test_unapplied_nodes_are_not_recorded_as_completed(self):
        store_migration_plan(self.lease, self.inventory)
        record_phase(self.lease, 'migrating')
        persist_applied_migrations(self.lease, self.inventory, set())
        self.assertFalse(PluginAppliedMigration.objects.exists())

    def test_plan_cannot_claim_a_different_plugins_schema(self):
        bad = {'acme_insights': {'plugin_id': 'another.plugin', 'files': {'0001_initial': 'a' * 64}}}
        with self.assertRaises(MigrationRejected):
            store_migration_plan(self.lease, bad)

    def test_database_rejects_rewriting_applied_digests_or_frozen_intent(self):
        store_migration_plan(self.lease, self.inventory)
        record_phase(self.lease, 'migrating')
        persist_applied_migrations(self.lease, self.inventory, {('acme_insights', '0001_initial')})
        for mutate in [lambda: PluginAppliedMigration.objects.update(file_sha256='f' * 64),
                       lambda: type(self.generation).objects.filter(pk=self.generation.pk).update(migration_plan={})]:
            with self.subTest(mutate=mutate), self.assertRaises(DatabaseError), transaction.atomic():
                mutate()
