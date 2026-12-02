"""Source footprint tests; PostgreSQL fencing is verified separately."""
from io import StringIO
import json
from unittest.mock import patch

from django.core.management import call_command
from django.db import connection
from django.db.migrations.recorder import MigrationRecorder
from django.test import TestCase

from identity.models import ServiceInstallation, Workspace


class InstallReviewTests(TestCase):
    identity = {'operation_id': 'a0000000-0000-4000-8000-000000000001',
                'instance_id': 'isolated-review', 'release_digest': 'a' * 64}
    initialization = {'username': 'review-admin', 'password': 'Review-Only!23456789',
                      'workspace_name': 'Independent support', 'workspace_slug': 'support'}

    def review(self):
        from identity.install_review import inspect_lineage, inspect_initialization
        lineage = inspect_lineage(connection)
        identity = inspect_initialization(connection, self.identity, self.initialization)
        return lineage, identity

    def initialize(self):
        with patch('sys.stdin', StringIO(json.dumps({**self.identity, **self.initialization}))):
            call_command('initialize_service', stdout=StringIO(), stderr=StringIO())

    def test_complete_migrations_and_empty_identity_are_read_only(self):
        before = set(MigrationRecorder(connection).applied_migrations())
        lineage, identity = self.review()
        self.assertTrue(lineage['migrations_complete'])
        self.assertGreater(lineage['applied_count'], 0)
        self.assertEqual(identity, {'state': 'not_initialized'})
        self.assertEqual(set(MigrationRecorder(connection).applied_migrations()), before)
        self.assertFalse(ServiceInstallation.objects.exists())

    def test_unknown_migration_and_inconsistent_history_are_refused(self):
        from identity.install_review import InstallationReviewError
        recorder = MigrationRecorder(connection)
        recorder.record_applied('foreign', 'private-canary-do-not-output')
        with self.assertRaises(InstallationReviewError) as caught:
            self.review()
        self.assertNotIn('private-canary', str(caught.exception))
        recorder.record_unapplied('foreign', 'private-canary-do-not-output')
        recorder.record_unapplied('identity', '0001_initial')
        with self.assertRaises(InstallationReviewError):
            self.review()

    def test_unrecorded_table_and_incomplete_columns_are_refused_without_repair(self):
        from identity.install_review import InstallationReviewError
        with connection.cursor() as cursor:
            cursor.execute('CREATE TABLE private_unrecorded_table (id integer)')
        with self.assertRaises(InstallationReviewError):
            self.review()
        with connection.cursor() as cursor:
            cursor.execute('DROP TABLE private_unrecorded_table')
            cursor.execute('ALTER TABLE identity_workspace ADD COLUMN private_extra_column integer')
        with self.assertRaises(InstallationReviewError):
            self.review()
        columns = {item.name for item in connection.introspection.get_table_description(connection.cursor(), 'identity_workspace')}
        self.assertIn('private_extra_column', columns)

    def test_owned_initializer_matches_and_foreign_receipt_is_not_adopted(self):
        from identity.install_review import InstallationReviewError
        self.initialize()
        _, state = self.review()
        self.assertEqual(state, {'state': 'initialized'})
        row = ServiceInstallation.objects.get(pk=1)
        row.release_digest = 'b' * 64
        row.save(update_fields=['release_digest'])
        with self.assertRaises(InstallationReviewError):
            self.review()
        row.refresh_from_db()
        self.assertEqual(row.release_digest, 'b' * 64)

    def test_identity_without_receipt_and_changed_admin_membership_are_refused(self):
        from identity.install_review import InstallationReviewError
        Workspace.objects.create(name='Unowned', slug='unowned')
        with self.assertRaises(InstallationReviewError):
            self.review()
        Workspace.objects.all().delete()
        self.initialize()
        from identity.models import Membership
        Membership.objects.update(role='viewer')
        with self.assertRaises(InstallationReviewError):
            self.review()
