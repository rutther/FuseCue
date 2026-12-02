import copy
from contextlib import nullcontext
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured
from django.http import HttpResponse
from django.test import RequestFactory

from pluginhost.sdk import Capability, PluginDefinition, Route, build_registry, guarded_route
from pluginhost.tests import test_artifacts


class SDKContractTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_artifacts.SignedBundleTests()
        self.fixture.setUp()
        self.manifest = {**copy.deepcopy(self.fixture.manifest), 'django_apps': ['sampleapp.apps.Config'],
                         'navigation': [{'key': 'analytics', 'label': '分析', 'route': 'plugin_admin:acme.insights:index', 'icon': 'chart-line'}]}
        def handler(*args, **kwargs):
            return None
        handler.__module__ = 'sampleapp.views'
        self.handler = handler
        self.definition = PluginDefinition('acme.insights',
            routes=(Route('index', '', handler, permission='analytics.view'),),
            capabilities=(Capability('analytics.metrics', handler),))
        self.cfg = type('Config', (), {'__module__': 'sampleapp.apps', 'name': 'sampleapp',
                                       'get_plugin_definition': lambda cfg: self.definition})()

    def build(self):
        bundle = self.fixture.verify(self.fixture.bundle(manifest=self.manifest))
        return build_registry(SimpleNamespace(bundles=(bundle,)), [self.cfg])

    def test_valid_declaration_is_bound_to_actual_signed_app_and_is_immutable(self):
        result = self.build()
        self.assertEqual(result['acme.insights'].definition.routes[0].name, 'index')
        with self.assertRaises(TypeError):
            result['other'] = result['acme.insights']

    def test_advertised_capability_navigation_or_foreign_handler_cannot_be_faked(self):
        for modification in ('capability', 'navigation', 'handler'):
            with self.subTest(modification=modification):
                saved_manifest = copy.deepcopy(self.manifest)
                saved_definition = self.definition
                if modification == 'capability':
                    self.manifest['capabilities'] = ['missing.capability']
                elif modification == 'navigation':
                    self.manifest['navigation'][0]['route'] = 'console:system_users'
                else:
                    self.definition = PluginDefinition('acme.insights', routes=(Route('index', '', lambda: None, 'analytics.view'),),
                                                       capabilities=self.definition.capabilities)
                with self.assertRaises(ImproperlyConfigured):
                    self.build()
                self.manifest, self.definition = saved_manifest, saved_definition

    def test_regular_routes_cannot_inherit_csrf_exemption_or_replace_host_site_converter(self):
        self.handler.csrf_exempt = True
        self.assertFalse(guarded_route('acme.insights', self.definition.routes[0]).csrf_exempt)
        for route in [Route('index', '<int:site_id>/', self.handler, 'analytics.view'),
                      Route('index', '../outside/', self.handler, 'analytics.view')]:
            self.definition = PluginDefinition('acme.insights', routes=(route,), capabilities=self.definition.capabilities)
            with self.assertRaises(ImproperlyConfigured):
                self.build()

    def test_authenticated_plugin_api_response_cannot_be_publicly_cached(self):
        def sensitive(request, *, context):
            return HttpResponse('private conversation')
        request = RequestFactory().get('/api/plugins/acme.insights/sites/1/private/')
        request.user = SimpleNamespace(is_authenticated=True)
        route = Route('private', 'private/', sensitive, 'analytics.view', kind='api')
        with patch('pluginhost.sdk.require_access', return_value=SimpleNamespace(site_id=1)), patch('pluginhost.sdk.execution_scope', nullcontext):
            response = guarded_route('acme.insights', route)(request, site_id=1)
        self.assertIn('no-store', response.get('Cache-Control', ''))
