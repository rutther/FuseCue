import io
from pathlib import Path
import zipfile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from django.test import SimpleTestCase

from pluginhost.artifacts import TrustRoot, verify_bundle
from pluginhost.first_party import build_source_bundle
from pluginhost.wheels import inspect_wheel


class FirstPartyBuildTests(SimpleTestCase):
    def test_actual_core_is_deterministic_complete_and_not_imported_by_builder(self):
        fixture_source = Path(__file__).resolve().parents[2] / 'first_party/siteos-conversations'
        source = fixture_source if fixture_source.is_dir() else Path(__file__).resolve().parents[4] / 'plugins/siteos-conversations'
        key = Ed25519PrivateKey.generate()
        first = build_source_bundle(source, signing_key=key, key_id='isolated-core', host_api='1.0.0')
        second = build_source_bundle(source, signing_key=key, key_id='isolated-core', host_api='1.0.0')
        self.assertEqual(first, second)
        bundle = verify_bundle(first, {'isolated-core': TrustRoot(public_key=key.public_key().public_bytes_raw())}, host_api='1.0.0')
        self.assertEqual(bundle.plugin_id, 'siteos.conversations')
        filename = bundle.manifest['wheel_files'][0]
        wheel = inspect_wheel(bundle.file_bytes(filename), Path(filename).name)
        files = dict(wheel.files)
        self.assertIn('siteos_conversations/api.py', files)
        self.assertIn('siteos_conversations/migrations/0001_initial.py', files)
        self.assertIn('siteos_conversations/templates/siteos_conversations/inbox.html', files)
        self.assertIn('assets/workspace.css', bundle.file_names)
        self.assertNotIn('test_core.py', files)
        self.assertFalse(any('__pycache__' in name or name.endswith(('.key', '.pem')) for name in files))
        self.assertEqual(wheel.requirements, ('Django>=5.2,<5.3',))
        with zipfile.ZipFile(io.BytesIO(first)) as archive:
            self.assertEqual(archive.namelist(), sorted(archive.namelist()))
