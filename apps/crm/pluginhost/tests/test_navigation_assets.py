from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse
from django.test import RequestFactory, TestCase, override_settings
from django.urls import include, path

from pluginhost.models import PluginAccessGrant, PluginInstallation, PluginSiteState
from pluginhost.operations import register_artifact
from pluginhost.sdk import LoadedPlugin, PluginDefinition, Route
from pluginhost.tests import test_artifacts
from pluginhost.tests.database import SiteSchemaMixin
from sitecore.models import Site


class NavigationAssetTests(SiteSchemaMixin, TestCase):
    def setUp(self):
        fixture = test_artifacts.SignedBundleTests()
        fixture.setUp()
        manifest = {**fixture.manifest, 'id': 'vendor.workspace', 'capabilities': [],
                    'permissions': ['workspace.read', 'workspace.configure'], 'navigation': [
                        {'key': 'workspace', 'label': '会话', 'route': 'plugin_admin:vendor.workspace:inbox', 'icon': 'messages-square'},
                        {'key': 'workspace.inbox', 'label': '收件箱', 'route': 'plugin_admin:vendor.workspace:inbox', 'icon': 'inbox'},
                        {'key': 'workspace.accounts', 'label': '渠道账号', 'route': 'plugin_admin:vendor.workspace:accounts', 'icon': 'plug'}]}
        payload = {**fixture.payload, 'assets/workspace.css': b'.workspace { color: #182d48; }', 'docs/internal.txt': b'not a public asset'}
        import hashlib
        manifest['files'] = {name: hashlib.sha256(body).hexdigest() for name, body in payload.items()}
        self.bundle = fixture.verify(fixture.bundle(manifest=manifest, payload=payload))
        self.artifact = register_artifact(self.bundle)
        self.installation = PluginInstallation.objects.create(plugin_id=self.bundle.plugin_id, artifact=self.artifact)
        self.site = Site.objects.create(code='navigation_a', name='A')
        self.other = Site.objects.create(code='navigation_b', name='B')
        self.user = get_user_model().objects.create_user('plugin-reader', is_staff=True)
        self.admin = get_user_model().objects.create_superuser('plugin-nav-admin')
        for site in (self.site, self.other):
            PluginSiteState.objects.create(site=site, installation=self.installation, enabled=True)
        self.grant = PluginAccessGrant.objects.create(site=self.site, installation=self.installation,
                                                      user=self.user, permissions=['workspace.read'])
        definition = PluginDefinition(self.bundle.plugin_id, routes=(
            Route('inbox', '', lambda request, context: HttpResponse(), 'workspace.read'),
            Route('accounts', 'accounts/', lambda request, context: HttpResponse(), 'workspace.configure')))
        self.registry = {self.bundle.plugin_id: LoadedPlugin(self.bundle, definition)}
        child = [path('', lambda request: HttpResponse(), name='inbox'),
                 path('accounts/', lambda request: HttpResponse(), name='accounts')]
        urlconf = ModuleType('plugin_navigation_fixture')
        urlconf.urlpatterns = [path('admin/plugins/', include(([
            path('vendor.workspace/sites/<int:site_id>/', include((child, 'vendor.workspace'), namespace='vendor.workspace'))],
            'plugin_admin'), namespace='plugin_admin'))]
        override = override_settings(ROOT_URLCONF=urlconf, SITEOS_PLUGIN_SNAPSHOT=SimpleNamespace(bundles=(self.bundle,)),
                                     DEBUG=True, SITEOS_PLUGIN_SYNTHETIC_SQLITE=True)
        override.enable()
        self.addCleanup(override.disable)

    def entries(self, user=None, **options):
        from pluginhost.navigation import navigation_entries
        with patch('pluginhost.navigation.registry', return_value=self.registry):
            return navigation_entries(user or self.user, **options)

    def test_navigation_respects_site_and_route_permissions_and_live_revocation(self):
        entries = self.entries(active_route='plugin_admin:vendor.workspace:inbox', site_id=self.site.pk)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]['label'], '会话')
        self.assertEqual([row['label'] for row in entries[0]['children']], ['收件箱'])
        self.assertTrue(entries[0]['active'])
        self.assertIn('/sites/' + str(self.site.pk) + '/', entries[0]['href'])
        self.assertEqual(self.entries(site_id=self.other.pk), [])
        PluginAccessGrant.objects.filter(pk=self.grant.pk).update(enabled=False)
        self.assertEqual(self.entries(site_id=self.site.pk), [])

    def test_disabled_or_wrong_version_never_appears_even_for_admin(self):
        self.assertEqual(len(self.entries(self.admin, site_id=self.site.pk)[0]['children']), 2)
        PluginSiteState.objects.filter(site=self.site).update(enabled=False)
        self.assertEqual(self.entries(self.admin, site_id=self.site.pk), [])
        PluginSiteState.objects.filter(site=self.site).update(enabled=True)
        PluginInstallation.objects.filter(pk=self.installation.pk).update(artifact=None)
        self.assertEqual(self.entries(self.admin), [])

    def test_assets_are_signed_declared_paths_and_require_current_site_access(self):
        from pluginhost.assets import asset_view
        request = RequestFactory().get('/admin/plugins/vendor.workspace/sites/1/assets/assets/workspace.css')
        request.user = self.user
        response = asset_view(request, plugin_id=self.bundle.plugin_id, site_id=self.site.pk, asset_path='assets/workspace.css')
        self.assertEqual(response.content, self.bundle.file_bytes('assets/workspace.css'))
        self.assertEqual(response['Content-Type'], 'text/css; charset=utf-8')
        self.assertIn('no-store', response['Cache-Control'])
        for asset_path in ['../docs/internal.txt', 'docs/internal.txt', 'wheels/private.whl', 'assets/missing.css']:
            with self.subTest(asset_path=asset_path), self.assertRaises(Http404):
                asset_view(request, plugin_id=self.bundle.plugin_id, site_id=self.site.pk, asset_path=asset_path)
        with self.assertRaises(PermissionDenied):
            asset_view(request, plugin_id=self.bundle.plugin_id, site_id=self.other.pk, asset_path='assets/workspace.css')

    def test_asset_request_during_real_queued_maintenance_is_retryable(self):
        from pluginhost.assets import asset_view
        from pluginhost.operations import submit_operation, claim_operation
        operation = submit_operation(actor=self.admin, plugin_id=self.bundle.plugin_id, action='upgrade', artifact=self.artifact,
                                     expected_revision=0, idempotency_key='asset-maintenance')
        claim_operation(operation.pk, worker_id='asset-fixture')
        request = RequestFactory().get('/admin/plugins/vendor.workspace/sites/1/resources/assets/workspace.css')
        request.user = self.user
        response = asset_view(request, plugin_id=self.bundle.plugin_id, site_id=self.site.pk, asset_path='assets/workspace.css')
        self.assertEqual(response.status_code, 503)
        self.assertIn('no-store', response['Cache-Control'])
