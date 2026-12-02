import copy
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, transaction
from django.test import TestCase

from pluginhost.generations import GenerationInfo
from pluginhost.lifecycle import plan_generation, mark_generation_ready, record_migration_success, record_health_success, commit_generation, complete_handoff, abort_preparation
from pluginhost.models import PluginControl, PluginInstallation, PluginOperationEvent, PluginRecoveryRequest, RuntimeGeneration
from pluginhost.operations import OperationConflict, claim_operation, fail_operation, record_phase, register_artifact, request_recovery, submit_operation
from pluginhost.tests import test_artifacts
from pluginhost.tests.database import SiteSchemaMixin


class LifecycleTests(SiteSchemaMixin, TestCase):
    def setUp(self):
        self.actor = get_user_model().objects.create_superuser('lifecycle-operator', password='isolated-only')
        self.fixture = test_artifacts.SignedBundleTests()
        self.fixture.setUp()

    def release(self, plugin_id='acme.insights', version='1.0.0', **changes):
        manifest = copy.deepcopy(self.fixture.manifest)
        manifest.update(id=plugin_id, version=version, django_apps=[plugin_id.replace('.', '_') + '.apps.Config'])
        manifest.update(changes)
        bundle = self.fixture.verify(self.fixture.bundle(manifest=manifest))
        artifact = register_artifact(bundle)
        return bundle, artifact

    def start(self, action, bundle, artifact, current=()):
        control = PluginControl.objects.get(pk='deployment')
        operation = submit_operation(actor=self.actor, action=action, plugin_id=bundle.plugin_id, artifact=artifact,
                                     expected_revision=control.revision, idempotency_key='request-' + str(control.revision))
        lease = claim_operation(operation.pk, worker_id='test-executor')
        generation, selected = plan_generation(lease, current, candidate=bundle if artifact else None)
        return operation, lease, generation, selected

    def ready(self, lease, generation, bundles):
        record_phase(lease, 'staging')
        info = GenerationInfo(generation.pk, Path('/synthetic-unused-by-journal'), (), tuple(bundles), 'a' * 64)
        mark_generation_ready(lease, info)
        return info

    def migrate_health_commit(self, lease, info):
        record_phase(lease, 'migrating')
        record_migration_success(lease)
        record_phase(lease, 'health')
        record_health_success(lease)
        record_phase(lease, 'handoff')
        commit_generation(lease, info)
        complete_handoff(lease, info)

    def test_database_activation_is_not_success_until_running_service_observed(self):
        bundle, artifact = self.release()
        operation, lease, generation, selected = self.start('install', bundle, artifact)
        info = self.ready(lease, generation, selected)
        record_phase(lease, 'migrating')
        record_migration_success(lease)
        record_phase(lease, 'health')
        record_health_success(lease)
        record_phase(lease, 'handoff')
        commit_generation(lease, info)
        operation.refresh_from_db()
        self.assertEqual((operation.status, operation.phase), ('running', 'observing'))
        self.assertEqual(PluginControl.objects.get(pk='deployment').busy_operation_id, operation.pk)
        fail_operation(lease, error_code='handoff_failed', needs_recovery=True)
        request_recovery(actor=self.actor, operation_id=operation.pk,
                         expected_revision=PluginControl.objects.get(pk='deployment').revision,
                         idempotency_key='observe-recovery')
        resumed = claim_operation(operation.pk, worker_id='observer-replacement')
        complete_handoff(resumed, info)
        operation.refresh_from_db()
        self.assertEqual(operation.status, 'succeeded')

    def install(self, bundle, artifact, current=()):
        operation, lease, generation, selected = self.start('install', bundle, artifact, current)
        info = self.ready(lease, generation, selected)
        self.migrate_health_commit(lease, info)
        return generation

    def test_host_api_11_plugin_installs_and_survives_another_plugin_uninstall(self):
        from pluginhost.artifacts import verify_bundle
        from pluginhost.bootstrap import HOST_API
        manifest = {**self.fixture.manifest, 'host_api': '>=1.1,<2'}
        current = verify_bundle(self.fixture.bundle(manifest=manifest), self.fixture.roots, host_api=HOST_API)
        artifact = register_artifact(current)
        self.install(current, artifact)
        other, other_artifact = self.release(plugin_id='acme.other')
        self.install(other, other_artifact, [current])
        _, _, _, selected = self.start('uninstall', other, None, [current, other])
        self.assertEqual([bundle.plugin_id for bundle in selected], [current.plugin_id])

    def test_success_commits_generation_installation_and_operation_together_without_site_enable(self):
        bundle, artifact = self.release()
        operation, lease, generation, selected = self.start('install', bundle, artifact)
        info = self.ready(lease, generation, selected)
        with self.assertRaises(OperationConflict):
            commit_generation(lease, info)
        self.migrate_health_commit(lease, info)
        operation.refresh_from_db()
        generation.refresh_from_db()
        self.assertEqual((operation.status, operation.phase, generation.status), ('succeeded', 'committed', 'active'))
        self.assertEqual(PluginInstallation.objects.get(pk=bundle.plugin_id).artifact_id, artifact.pk)
        self.assertEqual(PluginControl.objects.get(pk='deployment').active_generation_id, generation.pk)
        self.assertIsNone(PluginControl.objects.get(pk='deployment').busy_operation_id)
        self.assertFalse(PluginInstallation.objects.get(pk=bundle.plugin_id).pluginsitestate_set.exists())

    def test_migration_fact_is_retained_when_health_fails_and_old_code_is_not_falsely_committed(self):
        bundle, artifact = self.release(data_schema=2, compatible_data_schemas=[1, 2])
        operation, lease, generation, selected = self.start('install', bundle, artifact)
        self.ready(lease, generation, selected)
        record_phase(lease, 'migrating')
        record_migration_success(lease)
        fail_operation(lease, error_code='health_failed', needs_recovery=True)
        installation = PluginInstallation.objects.get(pk=bundle.plugin_id)
        self.assertEqual(installation.data_schema, 2)
        self.assertIsNone(installation.artifact_id)
        self.assertIsNone(PluginControl.objects.get(pk='deployment').active_generation_id)
        self.assertEqual(operation.events.filter(code='migration_recorded').count(), 1)

    def test_failed_candidate_before_migration_can_release_deployment_after_prior_service_restored(self):
        bundle, artifact = self.release()
        operation, lease, generation, selected = self.start('install', bundle, artifact)
        self.ready(lease, generation, selected)
        abort_preparation(lease)
        operation.refresh_from_db()
        generation.refresh_from_db()
        self.assertEqual((operation.status, generation.status), ('failed', 'failed'))
        self.assertIsNone(PluginControl.objects.get(pk='deployment').busy_operation_id)
        fixed, fixed_artifact = self.release(version='1.0.1')
        next_operation, *_ = self.start('install', fixed, fixed_artifact)
        self.assertNotEqual(next_operation.pk, operation.pk)

    def test_upgrade_retires_previous_generation_and_keeps_dependency_versions_checked(self):
        first, old = self.release()
        previous = self.install(first, old)
        newer, artifact = self.release(version='2.0.0', data_schema=2, compatible_data_schemas=[1, 2])
        _, lease, generation, selected = self.start('upgrade', newer, artifact, [first])
        info = self.ready(lease, generation, selected)
        self.migrate_health_commit(lease, info)
        previous.refresh_from_db()
        self.assertEqual(previous.status, 'retired')
        self.assertEqual(generation.parent_id, previous.pk)
        self.assertEqual(PluginInstallation.objects.get(pk=first.plugin_id).data_schema, 2)

    def test_retained_schema_protects_rollback_and_compatible_rollback_keeps_actual_schema(self):
        current, artifact = self.release(version='2.0.0', data_schema=2, compatible_data_schemas=[1, 2])
        self.install(current, artifact)
        compatible, old = self.release(version='1.1.0', compatible_data_schemas=[1, 2])
        _, lease, generation, selected = self.start('rollback', compatible, old, [current])
        info = self.ready(lease, generation, selected)
        self.migrate_health_commit(lease, info)
        self.assertEqual(PluginInstallation.objects.get(pk=current.plugin_id).data_schema, 2)

    def test_uninstall_preserves_schema_and_audit_and_removes_code_registration(self):
        bundle, artifact = self.release()
        self.install(bundle, artifact)
        _, lease, generation, selected = self.start('uninstall', bundle, None, [bundle])
        self.assertEqual(selected, ())
        info = self.ready(lease, generation, selected)
        self.migrate_health_commit(lease, info)
        installation = PluginInstallation.objects.get(pk=bundle.plugin_id)
        self.assertIsNone(installation.artifact_id)
        self.assertEqual(installation.data_schema, 1)
        self.assertEqual(RuntimeGeneration.objects.count(), 2)
        self.assertTrue(PluginOperationEvent.objects.exists())

    def test_current_bundle_snapshot_must_match_database_before_planning(self):
        bundle, artifact = self.release()
        self.install(bundle, artifact)
        newer, artifact2 = self.release(version='2.0.0')
        with self.assertRaises(OperationConflict):
            self.start('upgrade', newer, artifact2, [])

    def test_recovery_is_durable_idempotent_and_can_be_authorized_by_another_operator(self):
        bundle, artifact = self.release()
        operation, lease, generation, selected = self.start('install', bundle, artifact)
        self.ready(lease, generation, selected)
        fail_operation(lease, error_code='worker_interrupted', needs_recovery=True)
        get_user_model().objects.filter(pk=self.actor.pk).update(is_active=False)
        rescuer = get_user_model().objects.create_superuser('recovery-operator', password='isolated-only')
        revision = PluginControl.objects.get(pk='deployment').revision
        request = request_recovery(actor=rescuer, operation_id=operation.pk, expected_revision=revision, idempotency_key='recover-once')
        self.assertEqual(request_recovery(actor=rescuer, operation_id=operation.pk, expected_revision=revision, idempotency_key='recover-once').pk, request.pk)
        resumed = claim_operation(operation.pk, worker_id='replacement')
        self.assertEqual(resumed.epoch, lease.epoch + 1)
        restored, _ = plan_generation(resumed, [], candidate=bundle)
        self.assertEqual(restored.pk, generation.pk)
        self.assertEqual(PluginRecoveryRequest.objects.filter(operation=operation).count(), 1)
        request.refresh_from_db()
        self.assertIsNotNone(request.consumed_at)

    def test_persistent_release_and_event_records_cannot_be_rewritten(self):
        bundle, artifact = self.release()
        operation, lease, _, _ = self.start('install', bundle, artifact)
        for mutation in [lambda: type(artifact).objects.filter(pk=artifact.pk).update(version='forged'),
                         lambda: operation.events.update(code='forged'),
                         lambda: operation.events.all().delete()]:
            with self.subTest(mutation=mutation), self.assertRaises(DatabaseError), transaction.atomic():
                mutation()

    def test_revoked_pending_recovery_can_be_superseded_without_losing_history(self):
        bundle, artifact = self.release()
        operation, lease, _, _ = self.start('install', bundle, artifact)
        record_phase(lease, 'staging')
        fail_operation(lease, error_code='worker_interrupted', needs_recovery=True)
        first = request_recovery(actor=self.actor, operation_id=operation.pk,
                                 expected_revision=PluginControl.objects.get(pk='deployment').revision,
                                 idempotency_key='first-recovery')
        get_user_model().objects.filter(pk=self.actor.pk).update(is_active=False)
        self.assertIsNone(claim_operation(operation.pk, worker_id='waiting-worker'))
        rescuer = get_user_model().objects.create_superuser('replacement-rescuer', password='isolated-only')
        second = request_recovery(actor=rescuer, operation_id=operation.pk,
                                  expected_revision=PluginControl.objects.get(pk='deployment').revision,
                                  idempotency_key='replacement-recovery')
        first.refresh_from_db()
        self.assertIsNotNone(first.superseded_at)
        self.assertIsNone(first.consumed_at)
        self.assertIsNotNone(claim_operation(operation.pk, worker_id='replacement-worker'))
        second.refresh_from_db()
        self.assertIsNotNone(second.consumed_at)
