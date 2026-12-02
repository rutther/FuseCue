import copy
import io
import unittest
import zipfile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from pluginhost.artifacts import BundleError, verify_bundle
from pluginhost.builder import build_bundle
from pluginhost.tests import test_artifacts


class BundleBuilderTests(unittest.TestCase):
    def setUp(self):
        fixture = test_artifacts.SignedBundleTests()
        fixture.setUp()
        self.fixture = fixture
        self.descriptor = copy.deepcopy(fixture.manifest)
        del self.descriptor['files']

    def build(self, **kwargs):
        return build_bundle(
            kwargs.pop('descriptor', self.descriptor),
            kwargs.pop('payload', self.fixture.payload),
            signing_key=kwargs.pop('signing_key', self.fixture.key),
            key_id='firstparty-202611', host_api='1.0.0', **kwargs,
        )

    def test_reproducible_bytes_and_no_key_material_in_package(self):
        original = copy.deepcopy(self.descriptor)
        first = self.build()
        second = self.build(payload=dict(reversed(list(self.fixture.payload.items()))))
        self.assertEqual(first, second)
        self.assertEqual(self.descriptor, original)
        result = verify_bundle(first, self.fixture.roots, host_api='1.0.0')
        self.assertEqual(result.plugin_id, 'acme.insights')
        with zipfile.ZipFile(io.BytesIO(first)) as archive:
            self.assertEqual(set(archive.namelist()), {'manifest.json', 'signature.json', *self.fixture.payload})
            self.assertTrue(all(info.date_time == (1980, 1, 1, 0, 0, 0) for info in archive.infolist()))

    def test_builder_cannot_copy_stale_hashes_or_sign_invalid_metadata(self):
        for descriptor in [self.fixture.manifest, {**self.descriptor, 'version': 'garbage'}]:
            with self.subTest(descriptor=descriptor), self.assertRaises(BundleError):
                self.build(descriptor=descriptor)
        with self.assertRaises(BundleError):
            self.build(payload={'../escape.whl': b'x'})

    def test_bundle_is_bound_to_signing_key_and_payload(self):
        first = self.build()
        different_signer = self.build(signing_key=Ed25519PrivateKey.generate())
        with self.assertRaises(BundleError):
            verify_bundle(different_signer, self.fixture.roots, host_api='1.0.0')
        modified = self.build(payload={key: b'new version content' for key in self.fixture.payload})
        self.assertNotEqual(first, modified)
        self.assertNotEqual(self.fixture.verify(first).package_sha256, self.fixture.verify(modified).package_sha256)

    def test_payload_must_be_bounded_bytes(self):
        for payload in [{}, {next(iter(self.fixture.payload)): 'not bytes'}, {'docs/case.txt': b'a', 'docs/CASE.txt': b'b'}]:
            with self.subTest(payload=tuple(payload)), self.assertRaises(BundleError):
                self.build(payload=payload)
