from unittest.mock import patch
import unittest
from django.conf import settings
from django.db import connection, transaction
from django.test import TransactionTestCase, override_settings
from pluginhost.execution_scope import execution_scope, PluginRuntimeUnavailable


@override_settings(DEBUG=True, SITEOS_PLUGIN_SYNTHETIC_SQLITE=True)
class ServiceExecutionScopeTests(TransactionTestCase):
    def _fixture_teardown(self):
        self.assertTrue(settings.SITEOS_SERVICE_CONNECTOR_TEST)
        self.assertTrue(connection.settings_dict['NAME'].startswith(('file:memorydb_default', 'service_connector_test_')))

    def test_service_route_retains_maintenance_fence_without_outer_transaction(self):
        with execution_scope(mode='service'):
            self.assertFalse(connection.in_atomic_block)
            with transaction.atomic():
                self.assertTrue(connection.in_atomic_block)
            self.assertFalse(connection.in_atomic_block)
        with execution_scope():
            self.assertTrue(connection.in_atomic_block)

    def test_service_scope_refuses_outer_transaction_and_pending_deployment(self):
        with transaction.atomic(), self.assertRaises(PluginRuntimeUnavailable):
            with execution_scope(mode='service'):
                self.fail('Service scope accepted outer transaction')
        with patch('pluginhost.execution_scope.PluginControl.objects.filter') as query:
            query.return_value.exists.return_value = True
            with self.assertRaises(PluginRuntimeUnavailable):
                with execution_scope(mode='service'):
                    self.fail('Maintenance was bypassed')

    def test_sdk_service_route_is_non_atomic_even_when_request_transactions_are_enabled(self):
        from pluginhost.sdk import Route, guarded_route
        route = Route('remote', '', lambda request, **kwargs: None, permission='connections.use', execution='service')
        view = guarded_route('acme.connector', route)
        self.assertIn('default', view._non_atomic_requests)

    @unittest.skipUnless(connection.vendor == 'postgresql', 'Actual separate PG session fence')
    def test_real_pg_fence_blocks_exclusive_maintenance_without_an_idle_transaction(self):
        from pluginhost.candidate_steps import SCHEMA_LOCK
        observer = connection.copy(alias='service-fence-observer')
        observer.settings_dict['OPTIONS'].pop('pool', None)
        try:
            with execution_scope(mode='service'):
                self.assertFalse(connection.in_atomic_block)
                with observer.cursor() as cursor:
                    cursor.execute('SELECT pg_try_advisory_lock(%s,%s)', SCHEMA_LOCK)
                    self.assertFalse(cursor.fetchone()[0])
                    cursor.execute("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND state='idle in transaction'")
                    self.assertEqual(cursor.fetchone()[0], 0)
            with observer.cursor() as cursor:
                cursor.execute('SELECT pg_try_advisory_lock(%s,%s)', SCHEMA_LOCK)
                self.assertTrue(cursor.fetchone()[0])
                cursor.execute('SELECT pg_advisory_unlock(%s,%s)', SCHEMA_LOCK)
        finally:
            observer.close()
