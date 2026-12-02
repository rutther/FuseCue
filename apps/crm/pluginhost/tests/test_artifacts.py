from __future__ import annotations

import base64
import hashlib
import io
import json
import stat
import unittest
import zipfile

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from pluginhost.artifacts import ArchiveLimits, BundleError, TrustRoot, canonical_json, verify_bundle


DOMAIN=b'SiteOS.Plugin.Manifest.v1\x00'


class SignedBundleTests(unittest.TestCase):
    def setUp(self):
        self.key=Ed25519PrivateKey.generate()
        self.public=self.key.public_key().public_bytes(serialization.Encoding.Raw,serialization.PublicFormat.Raw)
        self.roots={'firstparty-202611':TrustRoot(public_key=self.public)}
        self.payload={'wheels/acme_insights-1.0.0-py3-none-any.whl':b'signed opaque wheel payload; executor validates wheel later'}
        self.manifest={'schema_version':1,'id':'acme.insights','name':'独立分析插件','version':'1.0.0',
                       'host_api':'>=1.0,<2','requires':{},'django_apps':['acme_insights.apps.InsightsConfig'],
                       'wheel_files':list(self.payload),'capabilities':['analytics.metrics'],'permissions':['analytics.view'],
                       'navigation':[{'key':'analytics','label':'分析','route':'analytics:index','icon':'chart-line'}],
                       'data_schema':1,'compatible_data_schemas':[1],
                       'files':{name:hashlib.sha256(body).hexdigest()for name,body in self.payload.items()}}

    def bundle(self,manifest=None,payload=None,extra=None,key=None,key_id='firstparty-202611',signature_override=None,raw_manifest=None):
        manifest=self.manifest if manifest is None else manifest
        body=raw_manifest if raw_manifest is not None else canonical_json(manifest)
        signature={'algorithm':'Ed25519','key_id':key_id,'signature':base64.b64encode((key or self.key).sign(DOMAIN+body)).decode()}
        if signature_override is not None:signature=signature_override
        out=io.BytesIO()
        with zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED)as archive:
            archive.writestr('manifest.json',body)
            archive.writestr('signature.json',json.dumps(signature).encode())
            for name,data in (self.payload if payload is None else payload).items():archive.writestr(name,data)
            for name,data in (extra or {}).items():archive.writestr(name,data)
        return out.getvalue()

    def verify(self,data,**kwargs):
        return verify_bundle(data,self.roots,host_api='1.0.0',**kwargs)

    def test_accepts_independent_generic_id_without_fixed_package_hash_list(self):
        verified=self.verify(self.bundle())
        self.assertEqual(verified.plugin_id,'acme.insights')
        self.assertEqual(verified.publisher_key_id,'firstparty-202611')
        self.assertEqual(verified.version,'1.0.0')
        self.assertEqual(verified.file_bytes(next(iter(self.payload))),next(iter(self.payload.values())))
        self.assertEqual(verified.manifest['django_apps'],['acme_insights.apps.InsightsConfig'])

    def test_same_signer_can_publish_new_version_without_host_hash_update(self):
        self.manifest['version']='1.2.0rc1'
        verified=self.verify(self.bundle())
        self.assertEqual(verified.version,'1.2.0rc1')

    def test_unknown_revoked_and_scoped_publishers_are_rejected(self):
        data=self.bundle()
        for roots in [{},{'firstparty-202611':TrustRoot(public_key=self.public,revoked=True)},
                      {'firstparty-202611':TrustRoot(public_key=self.public,allowed_plugin_ids=('other.plugin',))}]:
            with self.subTest(roots=tuple(roots)),self.assertRaises(BundleError):
                verify_bundle(data,roots,host_api='1.0.0')

    def test_invalid_signature_and_modified_manifest_are_rejected(self):
        wrong=Ed25519PrivateKey.generate()
        with self.assertRaises(BundleError):self.verify(self.bundle(key=wrong))
        archive=zipfile.ZipFile(io.BytesIO(self.bundle()))
        modified=json.loads(archive.read('manifest.json'));modified['name']='modified'
        out=io.BytesIO()
        with zipfile.ZipFile(out,'w')as rebuilt:
            for name in archive.namelist():rebuilt.writestr(name,canonical_json(modified)if name=='manifest.json'else archive.read(name))
        with self.assertRaises(BundleError):self.verify(out.getvalue())

    def test_modified_missing_or_undeclared_payload_is_rejected(self):
        for payload,extra in [({next(iter(self.payload)):b'tampered'},None),({},None),(None,{'undeclared.py':b'bad'})]:
            with self.subTest(payload=payload),self.assertRaises(BundleError):self.verify(self.bundle(payload=payload,extra=extra))

    def test_archive_paths_collisions_and_links_are_rejected(self):
        for name in ['../escape.py','/absolute.py','C:/drive.py','wheels/../escape.py','wheels\\escape.py','./alias.py','wheels/CON.whl','MANIFEST.JSON']:
            with self.subTest(name=name),self.assertRaises(BundleError):self.verify(self.bundle(extra={name:b'bad'}))
        data=self.bundle();out=io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(data))as source,zipfile.ZipFile(out,'w')as target:
            for name in source.namelist():target.writestr(name,source.read(name))
            link=zipfile.ZipInfo('symlink.py');link.create_system=3;link.external_attr=(stat.S_IFLNK|0o777)<<16
            target.writestr(link,b'/etc/passwd')
        with self.assertRaises(BundleError):self.verify(out.getvalue())

    def test_duplicate_json_keys_and_non_object_manifests_are_rejected(self):
        for raw in [b'[]',b'null',b'{"id":"one","id":"two"}',b'{"schema_version":NaN}']:
            with self.subTest(raw=raw),self.assertRaises(BundleError):self.verify(self.bundle(raw_manifest=raw))

    def test_host_and_dependency_constraints_use_pep440_and_validate(self):
        for host_spec in ['>=2','not-a-range']:
            self.manifest['host_api']=host_spec
            with self.subTest(host_spec=host_spec),self.assertRaises(BundleError):self.verify(self.bundle())
        self.manifest['host_api']='~=1.0';self.manifest['requires']={'acme.insights':'>=1'}
        with self.assertRaises(BundleError):self.verify(self.bundle())
        self.manifest['requires']={'conversation-core':'~=1.2'}
        self.assertEqual(self.verify(self.bundle()).manifest['requires'],{'conversation-core':'~=1.2'})

    def test_schema_types_and_reserved_host_modules_are_rejected(self):
        variants=[('schema_version',True),('requires',[]),('files',[]),('django_apps',['console.apps.ConsoleConfig']),
                  ('data_schema',True),('compatible_data_schemas',[True]),('permissions',['analytics.view','analytics.view']),
                  ('navigation',[{'key':'a','label':'A','route':'https://untrusted.example','icon':'a'}])]
        for field,value in variants:
            m={**self.manifest,field:value}
            with self.subTest(field=field),self.assertRaises(BundleError):self.verify(self.bundle(manifest=m))

    def test_archive_resource_limits_and_manifest_size_are_enforced(self):
        data=self.bundle()
        for limits in [ArchiveLimits(max_archive_bytes=20),ArchiveLimits(max_files=2),
                       ArchiveLimits(max_expanded_bytes=40),ArchiveLimits(max_manifest_bytes=20)]:
            with self.subTest(limits=limits),self.assertRaises(BundleError):self.verify(data,limits=limits)

    def test_verified_metadata_cannot_be_mutated_for_later_execution(self):
        verified=self.verify(self.bundle());copy=verified.manifest
        copy['django_apps'].append('malicious.apps.Config')
        self.assertEqual(verified.manifest['django_apps'],['acme_insights.apps.InsightsConfig'])


if __name__=='__main__':unittest.main()
