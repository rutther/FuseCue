import uuid
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, connection, transaction
from django.test import TestCase
from django.utils import timezone

from pluginhost.models import PluginArtifact, PluginControl, PluginOperation, PluginOperationEvent
from pluginhost.operations import (
    OperationConflict, LeaseLost, register_artifact, submit_operation,
    claim_operation, renew_lease, record_phase, fail_operation,
)
from pluginhost.tests import test_artifacts
from pluginhost.tests.database import SiteSchemaMixin


class OperationTests(SiteSchemaMixin, TestCase):
    def setUp(self):
        self.actor = get_user_model().objects.create_superuser('plugin-operator', password='isolated-only')
        self.fixture = test_artifacts.SignedBundleTests()
        self.fixture.setUp()
        self.bundle = self.fixture.verify(self.fixture.bundle())
        self.artifact = register_artifact(self.bundle)

    def submit(self, **kwargs):
        return submit_operation(
            actor=kwargs.pop('actor', self.actor), action='install', plugin_id=self.bundle.plugin_id,
            artifact=self.artifact, expected_revision=kwargs.pop('expected_revision', 0),
            idempotency_key=kwargs.pop('idempotency_key', 'request-1'), **kwargs,
        )

    def test_artifact_version_is_immutable_and_repeat_registration_is_idempotent(self):
        self.assertEqual(register_artifact(self.bundle).pk, self.artifact.pk)
        altered = self.fixture.verify(self.fixture.bundle(manifest={**self.fixture.manifest, 'name': 'changed'}))
        with self.assertRaises(OperationConflict):
            register_artifact(altered)
        self.assertEqual(PluginArtifact.objects.count(), 1)
        self.assertEqual(self.artifact.storage_key, self.bundle.package_sha256 + '.ncpkg')

    def test_operation_is_persistent_and_idempotency_cannot_change_actor_or_request(self):
        operation = self.submit()
        self.assertEqual(self.submit().pk, operation.pk)
        self.assertEqual(PluginOperation.objects.get(pk=operation.pk).status, 'queued')
        with self.assertRaises(OperationConflict):
            self.submit(expected_revision=9)
        second_actor = get_user_model().objects.create_superuser('other-operator', password='isolated-only')
        with self.assertRaises(OperationConflict):
            self.submit(actor=second_actor)
        self.assertEqual(PluginOperationEvent.objects.filter(operation=operation).count(), 1)

    def test_permission_and_artifact_binding_are_checked_before_enqueue(self):
        viewer = get_user_model().objects.create_user('viewer', password='isolated-only', is_staff=True)
        with self.assertRaises(PermissionDenied):
            self.submit(actor=viewer)
        with self.assertRaises(OperationConflict):
            submit_operation(actor=self.actor, action='install', plugin_id='other.plugin', artifact=self.artifact,
                             expected_revision=0, idempotency_key='wrong-target')
        self.assertFalse(PluginOperation.objects.exists())

    def test_preflight_is_rechecked_at_claim_and_only_one_operation_owns_deployment(self):
        first = self.submit()
        other = self.submit(idempotency_key='request-2')
        lease = claim_operation(first.pk, worker_id='worker-a')
        self.assertIsNotNone(lease)
        self.assertIsNone(claim_operation(other.pk, worker_id='worker-b'))
        fail_operation(lease, error_code='preflight_failed', needs_recovery=False)
        self.assertIsNone(claim_operation(other.pk, worker_id='worker-b'))
        other.refresh_from_db()
        self.assertEqual(other.status, 'failed')
        self.assertEqual(other.error_code, 'stale_preflight')
        self.assertEqual(PluginControl.objects.get(pk='deployment').revision, 1)

    def test_expired_lease_is_fenced_and_same_operation_can_resume_with_new_epoch(self):
        operation = self.submit()
        old = claim_operation(operation.pk, worker_id='old-worker')
        self.assertIsNone(claim_operation(operation.pk, worker_id='second-worker'))
        PluginOperation.objects.filter(pk=operation.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        with self.assertRaises(LeaseLost):
            record_phase(old, 'verifying')
        replacement = claim_operation(operation.pk, worker_id='replacement')
        self.assertGreater(replacement.epoch, old.epoch)
        with self.assertRaises(LeaseLost):
            renew_lease(old)
        record_phase(replacement, 'verifying')
        operation.refresh_from_db()
        self.assertEqual(operation.phase, 'verifying')

    def test_failure_after_side_effect_stage_requires_recovery_and_keeps_deployment_reserved(self):
        operation = self.submit()
        lease = claim_operation(operation.pk, worker_id='worker')
        record_phase(lease, 'staging')
        with self.assertRaises(OperationConflict):
            fail_operation(lease, error_code='health_failed', needs_recovery=False)
        fail_operation(lease, error_code='health_failed', needs_recovery=True)
        operation.refresh_from_db()
        self.assertEqual(operation.status, 'needs_recovery')
        self.assertEqual(PluginControl.objects.get(pk='deployment').busy_operation_id, operation.pk)
        blocked = self.submit(expected_revision=1, idempotency_key='another-request')
        self.assertIsNone(claim_operation(blocked.pk, worker_id='other'))

    def test_unknown_or_secret_bearing_error_text_cannot_be_written_to_audit(self):
        lease = claim_operation(self.submit().pk, worker_id='worker')
        with self.assertRaises(OperationConflict):
            fail_operation(lease, error_code='token=secret', needs_recovery=False)
        with self.assertRaises(OperationConflict):
            record_phase(lease, 'arbitrary phase with request payload')
        self.assertFalse(PluginOperationEvent.objects.filter(code__contains='secret').exists())

    def test_database_constraints_reject_duplicate_idempotency_and_partial_leases(self):
        operation = self.submit()
        with self.assertRaises(IntegrityError), transaction.atomic():
            PluginOperation.objects.create(
                action='install', plugin_id=operation.plugin_id, scope=operation.scope,
                idempotency_key=operation.idempotency_key, expected_revision=0,
                request_sha256='a' * 64, actor=self.actor, artifact=self.artifact,
            )
        with self.assertRaises(IntegrityError), transaction.atomic():
            PluginOperation.objects.filter(pk=operation.pk).update(status='running', lease_token=uuid.uuid4())

    def test_permission_revocation_blocks_queued_and_running_effects(self):
        operation = self.submit()
        get_user_model().objects.filter(pk=self.actor.pk).update(is_active=False)
        self.assertIsNone(claim_operation(operation.pk, worker_id='worker'))
        operation.refresh_from_db()
        self.assertEqual(operation.error_code, 'permission_revoked')
        get_user_model().objects.filter(pk=self.actor.pk).update(is_active=True)
        running = self.submit(idempotency_key='next-request')
        lease = claim_operation(running.pk, worker_id='worker')
        record_phase(lease, 'staging')
        get_user_model().objects.filter(pk=self.actor.pk).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            record_phase(lease, 'migrating')
        fail_operation(lease, error_code='permission_revoked', needs_recovery=True)
        running.refresh_from_db()
        self.assertEqual(running.status, 'needs_recovery')
