from types import SimpleNamespace

from django.http import HttpResponse
from django.test import RequestFactory, TestCase, override_settings

from pluginhost.models import PluginControl, RuntimeGeneration
from pluginhost.runtime_gate import RuntimeGateMiddleware, runtime_status
from pluginhost.tests.database import SiteSchemaMixin


class RuntimeGateTests(SiteSchemaMixin, TestCase):
    def setUp(self):
        self.middleware = RuntimeGateMiddleware(lambda request: HttpResponse('served'))
        self.factory = RequestFactory()

    @override_settings(SITEOS_PLUGIN_SNAPSHOT=None, SITEOS_PLUGIN_CONTROL_PLANE_ONLY=False)
    def test_clean_host_needs_no_plugin_installation(self):
        self.assertEqual(runtime_status()['ready'], True)
        self.assertEqual(self.middleware(self.factory.get('/admin/workbench/')).status_code, 200)

    def test_new_and_old_processes_cannot_serve_business_until_identity_matches(self):
        generation = RuntimeGeneration.objects.create(artifact_map={}, status='active', manifest_sha256='a'*64)
        PluginControl.objects.create(active_generation=generation)
        for snapshot, expected in [(None, 503), (SimpleNamespace(number=generation.pk, manifest_sha256='b'*64), 503),
                                   (SimpleNamespace(number=generation.pk, manifest_sha256='a'*64), 200)]:
            with self.subTest(snapshot=snapshot), override_settings(SITEOS_PLUGIN_SNAPSHOT=snapshot, SITEOS_PLUGIN_CONTROL_PLANE_ONLY=False):
                self.assertEqual(self.middleware(self.factory.post('/api/leads/submit/')).status_code, expected)
                self.assertEqual(self.middleware(self.factory.get('/healthz/')).status_code, 200)

    @override_settings(SITEOS_PLUGIN_SNAPSHOT=None, SITEOS_PLUGIN_CONTROL_PLANE_ONLY=True)
    def test_recovery_process_has_only_control_routes_even_with_active_generation(self):
        generation = RuntimeGeneration.objects.create(artifact_map={}, status='active', manifest_sha256='a'*64)
        PluginControl.objects.create(active_generation=generation)
        for path in ['/admin/system/plugins/', '/admin/login/', '/admin/logout/', '/static/console/app.css']:
            self.assertEqual(self.middleware(self.factory.get(path)).status_code, 200)
        for path in ['/admin/system/plugins-unsafe/', '/api/leads/submit/', '/admin/sales/leads/']:
            self.assertEqual(self.middleware(self.factory.get(path)).status_code, 503)
        self.assertFalse(runtime_status()['ready'])
