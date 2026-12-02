import hashlib
import gzip
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
import sys
from unittest.mock import Mock
from unittest.mock import patch
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from tools.service_deployer import runtime_release


class RuntimeReleaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.key = Ed25519PrivateKey.generate()
        self.public = self.key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        self.labels = {'siteos.conversations.source': 'a' * 64, 'siteos.conversations.bundle': 'b' * 64,
                       'siteos.conversations.recipe': 'c' * 64}
        self.layer = self.tar_bytes({'usr/local/share/example': b'synthetic image fixture'})
        self.config = {'architecture': 'amd64', 'os': 'linux', 'config': {'User': '10001:10001', 'Labels': self.labels},
                       'rootfs': {'type': 'layers', 'diff_ids': ['sha256:' + hashlib.sha256(self.layer).hexdigest()]}}
        self.archive = self.root / 'runtime.tar'

    @staticmethod
    def tar_bytes(files):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode='w') as archive:
            for name, body in files.items():
                member = tarfile.TarInfo(name)
                member.size = len(body)
                archive.addfile(member, io.BytesIO(body))
        return stream.getvalue()

    def make_archive(self, *, tags=None, extra=None, layer=None):
        config = runtime_release.canonical(self.config)
        self.image_id = 'sha256:' + hashlib.sha256(config).hexdigest()
        name = self.image_id.split(':')[1] + '.json'
        files = {name: config, 'fixture-layer/layer.tar': self.layer if layer is None else layer,
                 'manifest.json': json.dumps([{'Config': name, 'RepoTags': tags, 'Layers': ['fixture-layer/layer.tar']}]).encode(),
                 **(extra or {})}
        self.archive.write_bytes(self.tar_bytes(files))

    def make_oci(self, *, mutate_manifest=None, mutate_index=None, mutate_files=None, dual=True, config_identity=False,
                 attestation=False, mutate_attestation=None):
        files = {}
        def blob(body, media):
            digest = hashlib.sha256(body).hexdigest()
            files['blobs/sha256/' + digest] = body
            return {'mediaType': media, 'digest': 'sha256:' + digest, 'size': len(body)}
        config = blob(runtime_release.canonical(self.config), 'application/vnd.oci.image.config.v1+json')
        layer = blob(gzip.compress(self.layer, mtime=0), 'application/vnd.oci.image.layer.v1.tar+gzip')
        manifest = {'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.manifest.v1+json',
                    'config': config, 'layers': [layer]}
        if mutate_manifest:
            mutate_manifest(manifest)
        descriptor = blob(runtime_release.canonical(manifest), manifest['mediaType'])
        if attestation:
            statement = blob(runtime_release.canonical({'_type': 'https://in-toto.io/Statement/v0.1', 'subject': [],
                'predicateType': 'https://slsa.dev/provenance/v0.2', 'predicate': {'buildType': 'https://mobyproject.org/buildkit@v1'}}),
                'application/vnd.in-toto+json')
            metadata_config = blob(runtime_release.canonical({'architecture': 'unknown', 'os': 'unknown', 'config': {},
                'rootfs': {'type': 'layers', 'diff_ids': [statement['digest']]}}), 'application/vnd.oci.image.config.v1+json')
            statement['annotations'] = {'in-toto.io/predicate-type': 'https://slsa.dev/provenance/v0.2'}
            proof = blob(runtime_release.canonical({'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.manifest.v1+json',
                'config': metadata_config, 'layers': [statement]}), 'application/vnd.oci.image.manifest.v1+json')
            proof['annotations'] = {'vnd.docker.reference.type': 'attestation-manifest', 'vnd.docker.reference.digest': descriptor['digest']}
            proof['platform'] = {'os': 'unknown', 'architecture': 'unknown'}
            if mutate_attestation:
                mutate_attestation(proof)
            descriptor = blob(runtime_release.canonical({'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.index.v1+json',
                'manifests': [descriptor, proof]}), 'application/vnd.oci.image.index.v1+json')
        self.image_id = config['digest'] if config_identity else descriptor['digest']
        index = {'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.index.v1+json', 'manifests': [descriptor]}
        if mutate_index:
            mutate_index(index)
        files['index.json'] = runtime_release.canonical(index)
        files['oci-layout'] = b'{"imageLayoutVersion":"1.0.0"}'
        if dual:
            files['manifest.json'] = runtime_release.canonical([{'Config': 'blobs/sha256/' + config['digest'].split(':')[1],
                'RepoTags': None, 'Layers': ['blobs/sha256/' + layer['digest'].split(':')[1]]}])
        if mutate_files:
            mutate_files(files)
        self.archive.write_bytes(self.tar_bytes(files))

    def test_oci_graph_gzip_and_docker29_manifest_identity_are_verified(self):
        for dual, config_identity in ((True, False), (False, False), (True, True)):
            with self.subTest(dual=dual, config_identity=config_identity):
                self.make_oci(dual=dual, config_identity=config_identity)
                self.assertEqual(self.verify().image_id, self.image_id)

    def test_signed_oci_alternate_graph_or_tag_and_descriptor_fetch_are_refused(self):
        mutations = (
            lambda row: row['manifests'].append(dict(row['manifests'][0])),
            lambda row: row['manifests'][0].update(annotations={'org.opencontainers.image.ref.name': 'production:latest'}),
            lambda row: row['manifests'][0].update(urls=['https://example.invalid/unapproved']),
            lambda row: row['manifests'][0].update(size=row['manifests'][0]['size'] + 1),
            lambda row: row['manifests'][0].update(platform={'os': 'linux', 'architecture': 'arm64'}),
        )
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                self.make_oci(mutate_index=mutation)
                with self.assertRaises(ValueError):
                    self.verify()

    def test_oci_compatibility_manifest_must_reference_same_untagged_image(self):
        for field, value in (('RepoTags', ['production:latest']), ('Layers', ['missing.tar']), ('Config', 'foreign.json')):
            def mutate(files):
                row = json.loads(files['manifest.json'])
                row[0][field] = value
                files['manifest.json'] = runtime_release.canonical(row)
            with self.subTest(field=field):
                self.make_oci(mutate_files=mutate)
                with self.assertRaises(ValueError):
                    self.verify()

    def test_oci_missing_unreachable_wrong_hash_and_wrong_diffid_are_refused(self):
        def foreign(files):
            files['blobs/sha256/' + 'd' * 64] = b'foreign'
        def missing(files):
            del files[next(name for name, body in files.items() if body[:2] == b'\x1f\x8b')]
        def tampered(files):
            name = next(name for name, body in files.items() if body[:2] == b'\x1f\x8b')
            files[name] += b'changed'
        for mutation in (foreign, missing, tampered):
            with self.subTest(mutation=mutation):
                self.make_oci(mutate_files=mutation)
                with self.assertRaises(ValueError):
                    self.verify()
        self.config['rootfs']['diff_ids'] = ['sha256:' + 'e' * 64]
        self.make_oci()
        with self.assertRaises(ValueError):
            self.verify()

    def test_oci_compressed_size_budget_and_unknown_compression_are_refused(self):
        self.make_oci()
        with patch('tools.service_deployer.oci_layout.MAX_UNPACKED', len(self.layer) - 1):
            with self.assertRaisesRegex(ValueError, '限额'):
                self.verify()
        self.make_oci(mutate_manifest=lambda row: row['layers'][0].update(mediaType='application/vnd.oci.image.layer.v1.tar+zstd'))
        with self.assertRaises(ValueError):
            self.verify()

    def test_docker_buildkit_attestation_is_verified_as_bound_non_runnable_metadata(self):
        self.make_oci(attestation=True)
        self.assertEqual(self.verify().image_id, self.image_id)
        for mutation in (
            lambda row: row['annotations'].update({'vnd.docker.reference.digest': 'sha256:' + 'e' * 64}),
            lambda row: row.update(platform={'os': 'linux', 'architecture': 'amd64'}),
            lambda row: row.update(urls=['https://example.invalid/metadata']),
        ):
            with self.subTest(mutation=mutation):
                self.make_oci(attestation=True, mutate_attestation=mutation)
                with self.assertRaises(ValueError):
                    self.verify()

    def signed(self):
        document = runtime_release.runtime_document(self.archive, image_id=self.image_id, version='0.1.0',
            source_digest='a' * 64, bundle_digest='b' * 64, recipe_digest='c' * 64)
        return document, self.key.sign(runtime_release.DOMAIN + document)

    def verify(self):
        document, signature = self.signed()
        return runtime_release.verify_runtime(self.archive, document, signature, self.public, verifier=self.verifier)

    @staticmethod
    def verifier(data, sig, public):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        Ed25519PublicKey.from_public_bytes(public).verify(sig, data)

    def test_valid_archive_is_bound_to_external_publisher_and_exact_image(self):
        self.make_archive()
        release = self.verify()
        self.assertEqual(release.image_id, self.image_id)
        self.assertEqual(release.labels, self.labels)
        self.assertEqual(release.version, '0.1.0')
        self.assertGreater(release.archive_bytes, len(self.layer))

    def test_wrong_signature_changed_archive_and_changed_version_are_refused(self):
        self.make_archive()
        document, signature = self.signed()
        with self.assertRaises(ValueError):
            runtime_release.verify_runtime(self.archive, document, signature, bytes(32), verifier=self.verifier)
        self.archive.write_bytes(self.archive.read_bytes() + b'changed')
        with self.assertRaises(ValueError):
            runtime_release.verify_runtime(self.archive, document, signature, self.public,
                verifier=lambda data, sig, pub: self.key.public_key().verify(sig, data))

    def test_tag_overwrite_foreign_metadata_and_bad_layers_are_refused_even_if_signed(self):
        for options in ({'tags': ['production:latest']}, {'extra': {'../escape': b'bad'}},
                        {'extra': {'index.json': b'{}'}}, {'layer': b'changed-layer'}):
            with self.subTest(options=options):
                self.make_archive(**options)
                with self.assertRaises(ValueError):
                    self.verify()

    def test_signed_incorrect_runtime_user_and_source_contract_are_refused(self):
        self.config['config']['User'] = 'root'
        self.make_archive()
        with self.assertRaises(ValueError):
            self.verify()
        self.config['config']['User'] = '10001:10001'
        self.config['config']['Labels'] = {**self.labels, 'siteos.conversations.source': 'd' * 64}
        self.make_archive()
        with self.assertRaises(ValueError):
            self.verify()

    def test_import_checks_archive_again_and_inspects_actual_loaded_image(self):
        self.make_archive()
        release = self.verify()
        row = {'Id': self.image_id, 'Os': 'linux', 'Architecture': 'amd64', 'Config': self.config['config']}
        missing = subprocess.CompletedProcess([], 1, b'', b'Error: No such image')
        runner = Mock(side_effect=[missing, subprocess.CompletedProcess([], 0, b'loaded', b''),
                                  subprocess.CompletedProcess([], 0, json.dumps([row]).encode(), b'')])
        result = runtime_release.import_runtime(release, runner=runner)
        self.assertEqual(result['status'], 'imported')
        self.assertIn('load', runner.call_args_list[1].args[0])
        self.archive.write_bytes(self.archive.read_bytes() + b'changed')
        runner = Mock()
        with self.assertRaises(ValueError):
            runtime_release.import_runtime(release, runner=runner)
        runner.assert_not_called()

    def test_existing_exact_image_is_reused_and_daemon_failure_is_not_missing(self):
        self.make_archive()
        release = self.verify()
        row = {'Id': self.image_id, 'Os': 'linux', 'Architecture': 'amd64', 'Config': self.config['config']}
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps([row]).encode(), b''))
        self.assertEqual(runtime_release.import_runtime(release, runner=runner)['status'], 'already_present')
        self.assertEqual(runner.call_count, 1)
        runner = Mock(return_value=subprocess.CompletedProcess([], 1, b'', b'Cannot connect to Docker daemon'))
        with self.assertRaises(ValueError):
            runtime_release.import_runtime(release, runner=runner)
        self.assertEqual(runner.call_count, 1)

    def test_initial_verifier_imports_with_site_packages_disabled(self):
        project = Path(__file__).resolve().parents[2]
        result = subprocess.run([sys.executable, '-I', '-S', '-c',
            'import sys; sys.path.insert(0,sys.argv[1]); from tools.service_deployer import runtime_release; '
            'assert not {"django","cryptography","packaging"}&set(sys.modules); print("stdlib-only")', str(project)],
            capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), b'stdlib-only')
