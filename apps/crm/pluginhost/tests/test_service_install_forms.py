from unittest.mock import patch
from django.test import SimpleTestCase
from pluginhost.tests.test_service_install_client import CATALOG

SNAPSHOT={'target_instance':'owned-target','target_id':'data','path':'/owned/data','device':1,'inode':2,
    'mount_id':'owned-mount','total_bytes':100000,'free_bytes':90000,'available_inodes':100,
    'read_only':False,'writable_by_agent':True,'sampled_at':1000.0}


class ServiceInstallFormTests(SimpleTestCase):
    def values(self):
        return {'release_digest':'a'*64,'database_connection':'pg','program_target':'data','database_target':'data',
            'media_target':'data','temporary_target':'data','backup_target':'data','admin_username':'owned-admin','admin_password':'Owned-fixture-password-1!',
            'workspace_name':'Owned support','workspace_slug':'owned-support','confirm':True}

    def form(self,data,rows=None):
        from pluginhost.service_install.forms import InstallForm
        return InstallForm(data,catalog=CATALOG,inventory=rows or [SNAPSHOT])

    def test_plan_uses_only_approved_targets_and_no_secret_fields(self):
        form=self.form(self.values())
        self.assertTrue(form.is_valid(),form.errors)
        plan,initialization=form.installation()
        self.assertEqual(plan['storage_identity'],{'data':{'device':1,'inode':2,'mount_id':'owned-mount'}})
        self.assertEqual(plan['instance_id'],'owned-target')
        self.assertEqual(plan['public_url'],CATALOG['connections']['pg']['public_url'])
        self.assertNotIn('password',str(plan))
        self.assertEqual(initialization['password'],self.values()['admin_password'])

    def test_temporary_storage_is_explicit_and_survives_plan_serialization(self):
        values={**self.values(),'temporary_target':'data'}
        form=self.form(values)
        self.assertTrue(form.is_valid(),form.errors)
        plan,_=form.installation()
        self.assertEqual(plan['storage'].get('temporary'),'data')
        self.assertIn('temporary_target',form.fields)
        values.pop('temporary_target')
        self.assertFalse(self.form(values).is_valid())
        self.assertFalse(self.form({**values,'temporary_target':'/tmp'}).is_valid())

    def test_unauthorized_path_unchecked_confirmation_or_read_only_target_is_invalid(self):
        for change in ({'program_target':'/etc'},{'release_digest':'b'*64},{'confirm':False},{'workspace_slug':'../other'}):
            self.assertFalse(self.form({**self.values(),**change}).is_valid())
        self.assertFalse(self.form(self.values(),[{**SNAPSHOT,'read_only':True}]).is_valid())
        self.assertFalse(self.form(self.values(),[{**SNAPSHOT,'writable_by_agent':False}]).is_valid())

    def test_invalid_form_never_renders_initializer_password(self):
        values={**self.values(),'workspace_slug':'../invalid'}
        form=self.form(values)
        self.assertFalse(form.is_valid())
        self.assertNotIn(values['admin_password'],str(form))
