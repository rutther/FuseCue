import base64
import copy
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

from pluginhost.artifacts import BundleError
from pluginhost.bootstrap import bootstrap_runtime, host_environment, load_trust_roots
from pluginhost.tests import test_generations
from pluginhost.tests.wheel_fixtures import make_wheel


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_generations.GenerationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = self.fixture.root
        self.trust_file = self.root / 'publishers.json'
        self.trust = {'schema_version': 1, 'publishers': {
            'firstparty-202611': {'public_key': base64.b64encode(self.fixture.fixture.public).decode(),
                                 'revoked': False, 'allowed_plugin_ids': None}}}
        self.trust_file.write_text(json.dumps(self.trust))
        self.lock_file = self.root / 'requirements.lock'
        self.lock_file.write_text('Django==' + metadata.version('Django') + '\n')

    def test_public_key_configuration_is_strict_and_cannot_import_extra_key_material(self):
        roots = load_trust_roots(self.trust_file)
        self.assertEqual(roots['firstparty-202611'].public_key, self.fixture.fixture.public)
        values = self.trust['publishers']['firstparty-202611']
        for changes in [{'private_key': 'must not be accepted'}, {'revoked': 'false'},
                        {'public_key': 'invalid'}, {'allowed_plugin_ids': ['not/a/plugin']},
                        {'allowed_plugin_ids': ['one.plugin', 'one.plugin']}]:
            self.trust['publishers']['firstparty-202611'] = {**values, **changes}
            self.trust_file.write_text(json.dumps(self.trust))
            with self.subTest(changes=changes), self.assertRaises(BundleError):
                load_trust_roots(self.trust_file)

    def test_actual_host_lock_is_checked_without_importing_plugin_modules(self):
        versions, roots = host_environment(self.lock_file)
        self.assertEqual(versions['django'], metadata.version('Django'))
        self.assertIn('django', roots)
        self.lock_file.write_text('Django==999.0\n')
        with self.assertRaises(BundleError):
            host_environment(self.lock_file)
        self.lock_file.write_text('Django>=5\n')
        with self.assertRaises(BundleError):
            host_environment(self.lock_file)

    def test_no_plugin_runtime_does_not_create_directories_or_require_a_trust_file(self):
        absent = self.root / 'not-created'
        self.assertIsNone(bootstrap_runtime(absent, None, self.lock_file))
        self.assertFalse(absent.exists())

    def test_published_runtime_is_reverified_and_implicit_missing_trust_fails_closed(self):
        with self.fixture.store.exclusive() as lock:
            info = self.fixture.build(lock)
            self.fixture.store.publish(lock, info, expected_current=None, **self.fixture.policy())
        loaded = bootstrap_runtime(self.root, self.trust_file, self.lock_file)
        self.assertEqual(loaded.number, 1)
        self.assertEqual(loaded.django_apps, ('acme_insights.apps.InsightsConfig',))
        with self.assertRaises(BundleError):
            bootstrap_runtime(self.root, None, self.lock_file)
        self.trust['publishers']['firstparty-202611']['revoked'] = True
        self.trust_file.write_text(json.dumps(self.trust))
        with self.assertRaises(BundleError):
            bootstrap_runtime(self.root, self.trust_file, self.lock_file)

    def test_candidate_generation_does_not_publish_or_modify_current_pointer(self):
        with self.fixture.store.exclusive() as lock:
            self.fixture.build(lock)
        candidate = bootstrap_runtime(self.root, self.trust_file, self.lock_file, candidate=1)
        self.assertEqual(candidate.number, 1)
        self.assertFalse((self.root / 'current.json').exists())
        with self.assertRaises(BundleError):
            bootstrap_runtime(self.root, self.trust_file, self.lock_file, candidate=True)

    def test_existing_host_settings_load_signed_app_models_migrations_and_permissions_in_new_process(self):
        name, wheel = make_wheel(extra={
            'acme_insights/__init__.py': b'',
            'acme_insights/apps.py': b'from django.apps import AppConfig\nclass InsightsConfig(AppConfig):\n name="acme_insights"\n',
            'acme_insights/models.py': b'from django.db import models\nclass Report(models.Model):\n label=models.CharField(max_length=80)\n',
            'acme_insights/migrations/__init__.py': b'',
            'acme_insights/migrations/0001_initial.py': b'from django.db import migrations,models\nclass Migration(migrations.Migration):\n initial=True\n dependencies=[]\n operations=[migrations.CreateModel(name="Report",fields=[("id",models.BigAutoField(primary_key=True)),("label",models.CharField(max_length=80))])]\n',
        })
        manifest = copy.deepcopy(self.fixture.fixture.manifest)
        # A model-only fixture declares no UI/service capabilities. The SDK
        # rejects advertising the earlier opaque fixture's unimplemented UI.
        manifest.update(wheel_files=['wheels/' + name], files={'wheels/' + name: hashlib.sha256(wheel).hexdigest()},
                        capabilities=[], permissions=[], navigation=[])
        data = self.fixture.fixture.bundle(manifest=manifest, payload={'wheels/' + name: wheel})
        bundle = self.fixture.store.bundles.put(data, self.fixture.fixture.roots, host_api='1.0.0')
        with self.fixture.store.exclusive() as lock:
            info = self.fixture.store.prepare(lock, 1, [bundle], **self.fixture.policy())
            self.fixture.store.publish(lock, info, expected_current=None, **self.fixture.policy())
        app_root = Path(__file__).resolve().parents[2]
        environment = {**os.environ, 'PYTHONPATH': str(app_root), 'DJANGO_SETTINGS_MODULE': 'siteos_admin.settings',
                       'SITEOS_ADMIN_DEBUG': '1', 'SITEOS_ADMIN_SECRET_KEY': 'synthetic-runtime-test-only',
                       'SITEOS_ADMIN_DATABASE_URL': '', 'SITEOS_META_RUNTIME_ENABLED': '0', 'SITEOS_WHATSAPP_ALLOW_LIVE_SEND': '0',
                       'SITEOS_PLUGIN_ROOT': str(self.root), 'SITEOS_PLUGIN_TRUST_ROOTS_FILE': str(self.trust_file)}
        environment.pop('SITEOS_PLUGIN_CANDIDATE_GENERATION', None)
        script = '''
from unittest.mock import patch
with patch('dotenv.load_dotenv'):
 from django.conf import settings
 settings.DATABASES={'default':{'ENGINE':'django.db.backends.sqlite3','NAME':':memory:'}}
 import django
 django.setup()
from django.apps import apps
from django.core.management import call_command
call_command('migrate',interactive=False,verbosity=0)
model=apps.get_model('acme_insights','Report')
model.objects.create(label='independent installed model')
assert model.objects.get().label=='independent installed model'
from django.contrib.auth.models import Permission
assert Permission.objects.filter(content_type__app_label='acme_insights',codename='view_report').exists()
assert settings.SITEOS_PLUGIN_SNAPSHOT.number==1
print('runtime-model-migration-ok')
'''
        result = subprocess.run([sys.executable, '-c', script], env=environment, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', 'replace'))
        self.assertIn(b'runtime-model-migration-ok', result.stdout)
