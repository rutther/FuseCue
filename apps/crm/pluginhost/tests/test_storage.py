from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
import unittest

from pluginhost.artifacts import BundleError, TrustRoot
from pluginhost.storage import BundleStore
from pluginhost.tests import test_artifacts


class BundleStoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='siteos-plugin-store-test-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / 'artifacts'
        self.store = BundleStore(self.root)
        self.fixture = test_artifacts.SignedBundleTests()
        self.fixture.setUp()
        self.data = self.fixture.bundle()

    def put(self):
        return self.store.put(self.data, self.fixture.roots, host_api='1.0.0')

    def test_verified_bytes_roundtrip_and_repeated_upload_does_not_replace(self):
        bundle = self.put()
        path = self.root / (bundle.package_sha256 + '.ncpkg')
        before = path.stat().st_mtime_ns
        self.assertEqual(self.put().package_sha256, bundle.package_sha256)
        self.assertEqual(path.stat().st_mtime_ns, before)
        loaded = self.store.load(bundle.package_sha256, self.fixture.roots, host_api='1.0.0')
        self.assertEqual(loaded.manifest_json, bundle.manifest_json)
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_untrusted_upload_leaves_no_staged_code_and_revocation_applies_on_reload(self):
        with self.assertRaises(BundleError):
            self.store.put(self.data, {}, host_api='1.0.0')
        self.assertEqual(list(self.root.iterdir()), [])
        bundle = self.put()
        revoked = {'firstparty-202611': TrustRoot(self.fixture.public, revoked=True)}
        with self.assertRaises(BundleError):
            self.store.load(bundle.package_sha256, revoked, host_api='1.0.0')

    def test_corrupted_file_and_untrusted_digest_cannot_be_loaded_or_overwritten(self):
        bundle = self.put()
        path = self.root / (bundle.package_sha256 + '.ncpkg')
        path.write_bytes(b'corrupt')
        with self.assertRaises(BundleError):
            self.store.load(bundle.package_sha256, self.fixture.roots, host_api='1.0.0')
        with self.assertRaises(BundleError):
            self.put()
        self.assertEqual(path.read_bytes(), b'corrupt')
        for digest in ['../outside', 'A' * 64, 'a' * 63, None]:
            with self.subTest(digest=digest), self.assertRaises(BundleError):
                self.store.load(digest, self.fixture.roots, host_api='1.0.0')

    def test_concurrent_same_upload_publishes_one_identical_file_without_temp_leaks(self):
        with ThreadPoolExecutor(max_workers=4) as workers:
            hashes = list(workers.map(lambda _: self.put().package_sha256, range(8)))
        self.assertEqual(len(set(hashes)), 1)
        self.assertEqual(len(list(self.root.iterdir())), 1)

    def test_symlink_target_is_not_followed(self):
        bundle = self.fixture.verify(self.data)
        outside = Path(self.temporary.name) / 'outside'
        outside.write_bytes(self.data)
        destination = self.root / (bundle.package_sha256 + '.ncpkg')
        try:
            os.symlink(outside, destination)
        except OSError as error:
            self.skipTest('OS does not grant symlink creation: ' + type(error).__name__)
        with self.assertRaises(BundleError):
            self.put()
        with self.assertRaises(BundleError):
            self.store.load(bundle.package_sha256, self.fixture.roots, host_api='1.0.0')
        self.assertEqual(outside.read_bytes(), self.data)
