import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from pluginhost.artifacts import BundleError, canonical_json
from pluginhost.bootstrap import HOST_API
from pluginhost.generations import GenerationStore, InstallerBusy
from pluginhost.tests import test_artifacts
from pluginhost.tests.wheel_fixtures import make_wheel


class GenerationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='siteos-generation-test-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = GenerationStore(self.root)
        self.fixture = test_artifacts.SignedBundleTests()
        self.fixture.setUp()
        name, wheel = make_wheel()
        payload = {'wheels/' + name: wheel, 'docs/README.md': b'Independent signed plugin'}
        manifest = copy.deepcopy(self.fixture.manifest)
        manifest.update(wheel_files=['wheels/' + name], files={p: hashlib.sha256(b).hexdigest() for p, b in payload.items()})
        self.data = self.fixture.bundle(manifest=manifest, payload=payload)
        self.bundle = self.store.bundles.put(self.data, self.fixture.roots, host_api=HOST_API)

    def policy(self):
        return dict(trust_roots=self.fixture.roots, host_api=HOST_API,
                    host_versions={'Django': '5.2.18'}, host_imports={'django'}, python_version='3.12.12')

    def build(self, lock, number=1):
        return self.store.prepare(lock, number, [self.bundle], **self.policy())

    def test_builds_verified_files_without_import_and_does_not_activate_implicitly(self):
        with self.store.exclusive() as lock:
            info = self.build(lock)
        self.assertIsNone(self.store.current(**self.policy()))
        self.assertEqual(info.django_apps, ('acme_insights.apps.InsightsConfig',))
        self.assertEqual((info.packages_dir / 'acme_insights/apps.py').read_bytes(), b'class InsightsConfig: pass\n')
        self.assertEqual(self.store.load(1, **self.policy()).manifest_sha256, info.manifest_sha256)

    def test_pointer_compare_and_swap_and_empty_generation_removes_registration(self):
        with self.store.exclusive() as lock:
            first = self.build(lock)
            self.store.publish(lock, first, expected_current=None, **self.policy())
            empty = self.store.prepare(lock, 2, [], **self.policy())
            with self.assertRaises(BundleError):
                self.store.publish(lock, empty, expected_current=None, **self.policy())
            self.store.publish(lock, empty, expected_current=1, **self.policy())
        self.assertEqual(self.store.current(**self.policy()).number, 2)
        self.assertEqual(self.store.current(**self.policy()).django_apps, ())
        self.assertTrue((first.packages_dir / 'acme_insights/apps.py').is_file())

    def test_installer_os_lock_is_cross_process_and_released_after_error(self):
        script = "from pluginhost.generations import GenerationStore,InstallerBusy; import sys\ntry:\n with GenerationStore(sys.argv[1]).exclusive(): pass\nexcept InstallerBusy: sys.exit(3)"
        environment = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[2])}
        with self.assertRaisesRegex(RuntimeError, 'intentional'):
            with self.store.exclusive():
                child = subprocess.run([sys.executable, '-c', script, str(self.root)], env=environment,
                                       capture_output=True, timeout=10)
                self.assertEqual(child.returncode, 3, child.stderr.decode())
                raise RuntimeError('intentional')
        with self.store.exclusive() as lock:
            self.build(lock)

    def test_cannot_write_with_expired_lock_or_replace_existing_generation(self):
        with self.store.exclusive() as lock:
            self.build(lock)
            with self.assertRaises(BundleError):
                self.build(lock)
        with self.assertRaises(InstallerBusy):
            self.build(lock, number=2)

    def test_modified_extra_or_missing_code_and_forged_receipt_are_rejected(self):
        with self.store.exclusive() as lock:
            info = self.build(lock)
        code = info.packages_dir / 'acme_insights/apps.py'
        original = code.read_bytes()
        code.chmod(0o644)
        code.write_bytes(b'modified')
        receipt = info.packages_dir.parent / 'generation.json'
        receipt.chmod(0o644)
        descriptor = json.loads(receipt.read_bytes())
        descriptor['files']['packages/acme_insights/apps.py'] = hashlib.sha256(b'modified').hexdigest()
        receipt.write_bytes(canonical_json(descriptor))
        with self.assertRaises(BundleError):
            self.store.load(1, **self.policy())
        code.write_bytes(original)
        descriptor['files']['packages/acme_insights/apps.py'] = hashlib.sha256(original).hexdigest()
        receipt.write_bytes(canonical_json(descriptor))
        extra = info.packages_dir / 'unrecorded.py'
        extra.write_bytes(b'not signed')
        with self.assertRaises(BundleError):
            self.store.load(1, **self.policy())
        extra.unlink()
        code.unlink()
        with self.assertRaises(BundleError):
            self.store.load(1, **self.policy())

    def test_loading_rechecks_signed_bundle_and_revocation(self):
        with self.store.exclusive() as lock:
            self.build(lock)
        policy = self.policy()
        policy['trust_roots'] = {}
        with self.assertRaises(BundleError):
            self.store.load(1, **policy)

    def test_incomplete_generation_and_unbounded_pointer_are_not_loadable(self):
        with self.store.exclusive() as lock:
            self.store.prepare(lock, 1, [], **self.policy())
        receipt = self.root / 'generations/g00000001/generation.json'
        receipt.chmod(0o644)
        receipt.unlink()
        with self.assertRaises(BundleError):
            self.store.load(1, **self.policy())
        (self.root / 'current.json').write_bytes(b' ' * 8193)
        with self.assertRaises(BundleError):
            self.store.current(**self.policy())

    def test_runtime_apps_load_only_in_a_fresh_django_process(self):
        # The standard fixture intentionally raises on import. Replace it with
        # a real independent Django AppConfig and prove new-process loading.
        name, wheel = make_wheel(extra={
            'acme_insights/__init__.py': b'',
            'acme_insights/apps.py': b'from django.apps import AppConfig\nclass InsightsConfig(AppConfig):\n name="acme_insights"\n',
        })
        manifest = copy.deepcopy(self.fixture.manifest)
        manifest.update(wheel_files=['wheels/' + name], files={'wheels/' + name: hashlib.sha256(wheel).hexdigest()})
        data = self.fixture.bundle(manifest=manifest, payload={'wheels/' + name: wheel})
        bundle = self.store.bundles.put(data, self.fixture.roots, host_api=HOST_API)
        with self.store.exclusive() as lock:
            info = self.store.prepare(lock, 1, [bundle], **self.policy())
        script = 'import sys,faulthandler;faulthandler.dump_traceback_later(10,repeat=True);sys.dont_write_bytecode=True;sys.path.insert(0,sys.argv[1]);from django.conf import settings;settings.configure(INSTALLED_APPS=["acme_insights.apps.InsightsConfig"],SECRET_KEY="synthetic-only");import django;django.setup();from django.apps import apps;assert apps.is_installed("acme_insights");faulthandler.cancel_dump_traceback_later()'
        result = subprocess.run([sys.executable, '-c', script, str(info.packages_dir)], capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(self.store.load(1, **self.policy()).manifest_sha256, info.manifest_sha256)
