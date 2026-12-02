import copy
import unittest

from pluginhost.artifacts import BundleError
from pluginhost.wheels import inspect_wheel, validate_generation_wheels
from pluginhost.tests import test_artifacts
from pluginhost.tests.wheel_fixtures import make_wheel


class WheelPolicyTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_artifacts.SignedBundleTests()
        self.fixture.setUp()

    def bundle(self, **wheel_options):
        name, data = make_wheel(**wheel_options)
        payload = {'wheels/' + name: data}
        manifest = copy.deepcopy(self.fixture.manifest)
        import hashlib
        manifest.update(wheel_files=list(payload), files={path: hashlib.sha256(body).hexdigest() for path, body in payload.items()})
        return self.fixture.verify(self.fixture.bundle(manifest=manifest, payload=payload))

    def test_reads_real_wheel_record_without_importing_code(self):
        filename, data = make_wheel()
        wheel = inspect_wheel(data, filename)
        self.assertEqual(wheel.distribution, 'acme-insights')
        self.assertEqual(wheel.import_roots, ('acme_insights',))
        result = validate_generation_wheels([self.bundle()], host_versions={'Django': '5.2.18'}, python_version='3.12.12')
        self.assertEqual(len(result), 1)

    def test_rejects_path_escape_host_shadowing_and_startup_or_native_files(self):
        for path in ['../escape.py', 'console/__init__.py', 'sitecustomize.py',
                     'acme_insights/a.pth', 'acme_insights/native.pyd', 'payload-1.data/scripts/run']:
            with self.subTest(path=path), self.assertRaises(BundleError):
                filename, data = make_wheel(extra={path: b'bad'})
                inspect_wheel(data, filename)
        filename, data = make_wheel(package='requests')
        with self.assertRaises(BundleError):
            inspect_wheel(data, filename, reserved_imports={'requests'})

    def test_checks_record_completeness_digest_and_size(self):
        for record in [b'', b'../escape.py,sha256=bad,1\n', b'acme_insights/apps.py,sha256=bad,1\n']:
            with self.subTest(record=record), self.assertRaises(BundleError):
                filename, data = make_wheel(record_override=record)
                inspect_wheel(data, filename)

    def test_rejects_filename_metadata_tag_and_purelib_mismatches(self):
        filename, data = make_wheel()
        with self.assertRaises(BundleError):
            inspect_wheel(data, filename.replace('1.0.0', '2.0.0'))
        for metadata in [b'Wheel-Version: 2.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n',
                         b'Wheel-Version: 1.0\nRoot-Is-Purelib: false\nTag: py3-none-any\n']:
            filename, data = make_wheel(wheel_metadata=metadata)
            with self.assertRaises(BundleError):
                inspect_wheel(data, filename)

    def test_offline_dependencies_must_already_be_locked_and_compatible(self):
        good = self.bundle(requirements=['Django>=5.2,<6'])
        self.assertEqual(len(validate_generation_wheels([good], host_versions={'Django': '5.2.18'}, python_version='3.12.12')), 1)
        for requirements, python_version in [(['missing>=1'], '3.12.12'), (['Django>=6'], '3.12.12'),
                                              (['Django @ https://example.invalid/code.whl'], '3.12.12'),
                                              (['Django[arbitrary]>=5'], '3.12.12'), ([], '3.10.0')]:
            with self.subTest(requirements=requirements), self.assertRaises(BundleError):
                validate_generation_wheels([self.bundle(requirements=requirements)], host_versions={'Django': '5.2.18'}, python_version=python_version)

    def test_bundle_app_entrypoint_and_primary_version_must_match_wheel(self):
        for options in [{'package': 'unrelated'}, {'version': '2.0.0'}]:
            with self.subTest(options=options), self.assertRaises(BundleError):
                validate_generation_wheels([self.bundle(**options)], host_versions={}, python_version='3.12.12')

    def test_installed_distribution_and_cross_bundle_paths_cannot_be_overwritten(self):
        bundle = self.bundle()
        with self.assertRaises(BundleError):
            validate_generation_wheels([bundle], host_versions={'acme-insights': '0.9'}, python_version='3.12.12')
        with self.assertRaises(BundleError):
            validate_generation_wheels([bundle, bundle], host_versions={}, python_version='3.12.12')
