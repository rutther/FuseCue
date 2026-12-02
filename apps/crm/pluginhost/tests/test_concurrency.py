from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import os
import unittest
import uuid

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection, connections
from django.test import TransactionTestCase

from pluginhost.models import PluginArtifact, PluginControl, PluginOperation
from pluginhost.operations import Lease, register_artifact, submit_operation, claim_operation, fail_operation
from pluginhost.tests import test_artifacts


@unittest.skipUnless(connection.vendor == 'postgresql', 'Requires real PostgreSQL locks and independent sessions')
class PostgreSQLConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.assertEqual(os.environ.get('SITEOS_PLUGIN_NATIVE_TEST'), '1')
        self.assertEqual(connection.settings_dict['NAME'], 'pluginhost_test')
        self.uid = uuid.uuid4().hex[:12]
        self.actor = get_user_model().objects.create_superuser('concurrent-' + self.uid, password='isolated-only')
        fixture = test_artifacts.SignedBundleTests()
        fixture.setUp()
        fixture.manifest['id'] = 'acme.insights-' + self.uid
        self.bundle = fixture.verify(fixture.bundle())
        self.artifact = register_artifact(self.bundle)
        self.revision = PluginControl.objects.get(pk='deployment').revision

    def tearDown(self):
        # Finish only our synthetic verifier-stage lease. Retain audit evidence
        # until the owning disposable cluster is destroyed; never flush the
        # real SQL chain's append-only audit tables.
        for operation in PluginOperation.objects.filter(actor=self.actor, status='running'):
            fail_operation(Lease(operation.pk, operation.lease_token, operation.lease_epoch),
                           error_code='worker_interrupted', needs_recovery=False)

    def _fixture_teardown(self):
        self.assertEqual(os.environ.get('SITEOS_PLUGIN_NATIVE_TEST'), '1')
        self.assertEqual(connection.settings_dict['HOST'], '127.0.0.1')
        self.assertEqual(connection.settings_dict['NAME'], 'pluginhost_test')

    def race(self, callback):
        barrier = Barrier(2, timeout=10)

        def work(index):
            close_old_connections()
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET statement_timeout='10s'")
                    cursor.execute('SELECT pg_backend_pid()')
                    pid = cursor.fetchone()[0]
                barrier.wait()
                return pid, callback(index)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(work, range(2)))
        self.assertEqual(len({pid for pid, _ in results}), 2, 'Racers must use different PG sessions')
        return [result for _, result in results]

    def submit(self, key):
        actor = get_user_model().objects.get(pk=self.actor.pk)
        return submit_operation(actor=actor, action='install', plugin_id=self.bundle.plugin_id,
                                artifact=self.artifact, expected_revision=self.revision, idempotency_key=key + '-' + self.uid)

    def test_duplicate_artifact_registration_has_one_immutable_identity(self):
        identities = self.race(lambda _: register_artifact(self.bundle).pk)
        self.assertEqual(identities[0], identities[1])
        self.assertEqual(PluginArtifact.objects.filter(plugin_id=self.bundle.plugin_id).count(), 1)

    def test_same_request_concurrently_enqueues_once(self):
        identities = self.race(lambda _: self.submit('same-request').pk)
        self.assertEqual(identities[0], identities[1])
        self.assertEqual(PluginOperation.objects.filter(actor=self.actor).count(), 1)

    def test_two_workers_claim_same_operation_only_once(self):
        operation = self.submit('one-request')
        leases = self.race(lambda index: claim_operation(operation.pk, worker_id=f'worker-{index}'))
        self.assertEqual(sum(lease is not None for lease in leases), 1)
        operation.refresh_from_db()
        self.assertEqual(operation.lease_epoch, 1)

    def test_two_different_operations_cannot_own_deployment_together(self):
        operations = [self.submit('request-a'), self.submit('request-b')]
        leases = self.race(lambda index: claim_operation(operations[index].pk, worker_id=f'worker-{index}'))
        winners = [lease for lease in leases if lease is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(PluginControl.objects.get(pk='deployment').busy_operation_id, winners[0].operation_id)

    def test_schema_advisory_lock_blocks_other_real_pg_sessions(self):
        from pluginhost.candidate_steps import SCHEMA_LOCK, schema_lock
        def attempt(_):
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_try_advisory_lock(%s,%s)', SCHEMA_LOCK)
                acquired = cursor.fetchone()[0]
                if acquired:
                    cursor.execute('SELECT pg_advisory_unlock(%s,%s)', SCHEMA_LOCK)
                return acquired
        with schema_lock():
            self.assertEqual(self.race(attempt), [False, False])

    def test_active_plugin_execution_blocks_schema_change_in_other_sessions(self):
        from pluginhost.candidate_steps import SCHEMA_LOCK
        from pluginhost.execution_scope import execution_scope
        def attempt(_):
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_try_advisory_lock(%s,%s)', SCHEMA_LOCK)
                acquired = cursor.fetchone()[0]
                if acquired:
                    cursor.execute('SELECT pg_advisory_unlock(%s,%s)', SCHEMA_LOCK)
                return acquired
        with execution_scope():
            self.assertEqual(self.race(attempt), [False, False])
