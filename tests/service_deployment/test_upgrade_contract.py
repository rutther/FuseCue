"""Compatibility derives from authenticated contents, never version/count alone."""
from dataclasses import asdict
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
import uuid

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding,PublicFormat
from tools.service_deployer.release import release_document,verify_release


class UpgradeContractTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('tools.service_deployer.upgrade_contract'),
            'A compatible upgrade needs an authenticated schema contract before stopping the old app')
        from tools.service_deployer.upgrade_contract import compatible_releases,ReleaseTransition,parse_transition
        self.compatible,self.Transition,self.parse=compatible_releases,ReleaseTransition,parse_transition
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.key=Ed25519PrivateKey.generate()
        self.public=self.key.public_key().public_bytes(Encoding.Raw,PublicFormat.Raw)
        self.files={name:'# same schema\n' for name in (
            'identity/models.py','serviceauth/models.py','siteos_conversations/models.py','siteos_conversations/apps.py',
            'identity/migrations/__init__.py','identity/migrations/0001_initial.py',
            'serviceauth/migrations/__init__.py','serviceauth/migrations/0001_initial.py',
            'service/domain_migrations/__init__.py','service/domain_migrations/0001_initial.py')}
        self.files.update({'manage.py':'# trusted entry\n','requirements-source.txt':'Django==5.2.18 --hash=sha256:'+'a'*64+'\n',
            'service/settings.py':"INSTALLED_APPS = ['identity', 'serviceauth', 'siteos_conversations']\nMIGRATION_MODULES = {'siteos_conversations':'service.domain_migrations'}\nDEFAULT_AUTO_FIELD='django.db.models.BigAutoField'\nCOOKIE_SCOPE='old'\n"})
        self.before=self.signed('before','0.1.24')
        self.after=self.signed('after','0.1.26',{'service/settings.py':self.files['service/settings.py'].replace("'old'","'new'")})

    def signed(self,name,version,changes=None):
        directory=self.root/name;directory.mkdir()
        for path,body in {**self.files,**(changes or {})}.items():
            if body is None:continue
            target=directory/path;target.parent.mkdir(parents=True,exist_ok=True);target.write_text(body,encoding='utf-8')
        document=release_document(directory,version=version,required_bytes=8192)
        return verify_release(directory,document,self.key.sign(b'SiteOS.Service.Release.v1\0'+document),self.public)

    def transition(self,**changes):
        return {'request_id':str(uuid.uuid4()),'installation_id':str(uuid.uuid4()),'instance_id':'original-business',
            'from_release':'a'*64,'to_release':'b'*64,'from_epoch':1,'to_epoch':2,'schema_hash':'c'*64,
            'contract_hash':'d'*64,'mode':'upgrade','reverts':None,**changes}

    def test_cookie_only_change_is_compatible_and_contract_is_stable(self):
        first=self.compatible(self.before,self.after)
        self.assertEqual(first,self.compatible(self.before,self.after))
        self.assertEqual(first['from_release'],self.before.digest)
        self.assertEqual(first['to_release'],self.after.digest)
        self.assertRegex(first['schema_hash'],r'^[a-f0-9]{64}$')
        self.assertEqual(first['mode'],'upgrade')

    def test_baked_tree_schema_matches_signed_contract_without_manifest_in_image(self):
        from tools.service_deployer.upgrade_contract import schema_fingerprint,baked_schema_fingerprint
        self.assertEqual(schema_fingerprint(self.after),baked_schema_fingerprint(self.after.root))
        (self.after.root/'identity/models.py').write_text('# incompatible model',encoding='utf-8')
        self.assertNotEqual(schema_fingerprint(self.before),baked_schema_fingerprint(self.after.root))
        (self.after.root/'requirements-source.txt').unlink()
        with self.assertRaises(ValueError):baked_schema_fingerprint(self.after.root)

    def test_same_migration_count_but_changed_content_model_or_dependency_refuses(self):
        for index,name in enumerate(('identity/migrations/0001_initial.py','identity/models.py',
                'siteos_conversations/apps.py','requirements-source.txt')):
            after=self.signed('changed'+str(index),'0.1.26',{name:self.files[name]+'# changed\n'})
            with self.subTest(name=name),self.assertRaises(ValueError):self.compatible(self.before,after)

    def test_new_or_removed_migration_and_missing_required_contract_refuse(self):
        for index,changes in enumerate(({'identity/migrations/0002_new.py':'# new'},
                {'identity/migrations/0001_initial.py':None},{'requirements-source.txt':None},
                {'serviceauth/models.py':None})):
            after=self.signed('changed'+str(index),'0.1.26',changes)
            with self.subTest(index=index),self.assertRaises(ValueError):self.compatible(self.before,after)

    def test_schema_app_registry_changes_or_dynamic_reassignment_refuse(self):
        for index,extra in enumerate(("INSTALLED_APPS.append('foreign')\n",
                "MIGRATION_MODULES={'siteos_conversations':'other'}\n", "AUTH_USER_MODEL='custom.User'\n",
                "INSTALLED_APPS=['other']\n", "DATABASE_ROUTERS=['custom.Router']\n")):
            after=self.signed('changed'+str(index),'0.1.26',{'service/settings.py':self.files['service/settings.py']+extra})
            with self.subTest(index=index),self.assertRaises(ValueError):self.compatible(self.before,after)

    def test_changed_verified_tree_or_unsigned_object_refuses(self):
        (self.after.root/'identity/models.py').write_text('# tampered after signing',encoding='utf-8')
        with self.assertRaises(ValueError):self.compatible(self.before,self.after)
        with self.assertRaises(ValueError):self.compatible(self.before,object())

    def test_normal_upgrade_requires_a_new_forward_version_and_rollback_is_explicit(self):
        for target in (self.before,self.signed('rebuild','0.1.24',{'manage.py':'# another build'})):
            with self.assertRaises(ValueError):self.compatible(self.before,target)
        with self.assertRaises(ValueError):self.compatible(self.after,self.before)
        reverse=self.compatible(self.after,self.before,mode='rollback')
        self.assertEqual(reverse['mode'],'rollback')
        self.assertEqual(reverse['schema_hash'],self.compatible(self.before,self.after)['schema_hash'])

    def test_closed_transition_roundtrip_does_not_accept_paths_or_secret_fields(self):
        value=self.transition();transition=self.parse(json.dumps(value))
        self.assertEqual(asdict(transition),value)
        for changes in ({'path':'/unapproved'},{'sql':'UPDATE anything'}, {'password':'private-canary'},
                {'image':'app:latest'},{'from_release':'b'*64},{'from_epoch':True},{'to_epoch':3}):
            with self.subTest(changes=list(changes)),self.assertRaises(ValueError) as caught:
                self.parse(json.dumps({**value,**changes}))
            self.assertNotIn('private-canary',str(caught.exception))

    def test_rollback_requires_another_receipt_and_upgrade_cannot_revert(self):
        value=self.transition()
        with self.assertRaises(ValueError):self.parse(json.dumps({**value,'mode':'rollback'}))
        with self.assertRaises(ValueError):self.parse(json.dumps({**value,'reverts':str(uuid.uuid4())}))
        with self.assertRaises(ValueError):self.parse(json.dumps({**value,'mode':'rollback','reverts':value['request_id']}))
        result=self.parse(json.dumps({**value,'mode':'rollback','reverts':str(uuid.uuid4())}))
        self.assertEqual(result.mode,'rollback')

    def test_duplicate_fields_oversize_noncanonical_id_and_wrong_mode_refuse(self):
        value=self.transition()
        for body in ('{"mode":"upgrade","mode":"rollback"}', ' '*16385,
                json.dumps({**value,'request_id':value['request_id'].replace('-','')}),
                json.dumps({**value,'mode':'restart'}),json.dumps({**value,'instance_id':'unsafe;command'})):
            with self.assertRaises(ValueError):self.parse(body)
