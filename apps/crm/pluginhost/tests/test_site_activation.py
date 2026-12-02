from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings

from pluginhost.dependencies import DependencyError
from pluginhost.execution_scope import execution_scope, PluginRuntimeUnavailable
from pluginhost.lifecycle import commit_site_state
from pluginhost.models import PluginControl, PluginInstallation, PluginSiteState
from pluginhost.operations import claim_operation, register_artifact, submit_operation
from pluginhost.tests import test_artifacts
from pluginhost.tests.database import SiteSchemaMixin
from sitecore.models import Site


@override_settings(DEBUG=True, SITEOS_PLUGIN_SYNTHETIC_SQLITE=True)
class SiteActivationTests(SiteSchemaMixin, TestCase):
    def setUp(self):
        self.actor = get_user_model().objects.create_superuser('site-plugin-admin')
        self.site = Site.objects.create(code='site_plugin_a', name='A')
        self.other = Site.objects.create(code='site_plugin_b', name='B')
        fixture = test_artifacts.SignedBundleTests()
        fixture.setUp()
        self.parent = fixture.verify(fixture.bundle())
        self.child = fixture.verify(fixture.bundle(manifest={**fixture.manifest, 'id': 'acme.child',
                                    'django_apps': ['acme_child.apps.Config'], 'requires': {self.parent.plugin_id: '>=1,<2'}}))
        for bundle in (self.parent, self.child):
            PluginInstallation.objects.create(plugin_id=bundle.plugin_id, artifact=register_artifact(bundle))

    def submit(self, bundle, action):
        revision = PluginControl.objects.get(pk='deployment').revision
        operation = submit_operation(actor=self.actor, action=action, plugin_id=bundle.plugin_id, site=self.site,
                                     expected_revision=revision, idempotency_key='site-' + str(revision))
        return operation, claim_operation(operation.pk, worker_id='site-fixture')

    def test_enable_disable_changes_only_selected_site_and_no_runtime_generation(self):
        for action, expected in [('enable', True), ('disable', False)]:
            operation, lease = self.submit(self.parent, action)
            with self.assertRaises(PluginRuntimeUnavailable), execution_scope():
                pass
            commit_site_state(lease, [self.parent, self.child])
            operation.refresh_from_db()
            self.assertEqual(operation.status, 'succeeded')
            self.assertEqual(PluginSiteState.objects.get(site=self.site, installation_id=self.parent.plugin_id).enabled, expected)
            self.assertFalse(PluginSiteState.objects.filter(site=self.other).exists())
            self.assertIsNone(PluginControl.objects.get(pk='deployment').active_generation_id)
            with execution_scope():
                pass

    def test_dependencies_cannot_be_enabled_out_of_order_or_silently_cascaded(self):
        operation, lease = self.submit(self.child, 'enable')
        with self.assertRaises(DependencyError):
            commit_site_state(lease, [self.parent, self.child])
        self.assertFalse(PluginSiteState.objects.exists())

    def test_revoked_operator_cannot_commit_an_accepted_site_request(self):
        _, lease = self.submit(self.parent, 'enable')
        get_user_model().objects.filter(pk=self.actor.pk).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            commit_site_state(lease, [self.parent, self.child])
        self.assertFalse(PluginSiteState.objects.exists())
