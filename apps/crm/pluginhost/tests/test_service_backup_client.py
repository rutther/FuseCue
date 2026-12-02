import copy
import importlib.util
import time
import uuid
from unittest.mock import patch
from django.test import SimpleTestCase,override_settings
from pluginhost.tests.test_service_install_client import AGENTS,CATALOG


@override_settings(SITEOS_SERVICE_INSTALL_AGENTS=AGENTS)
class ServiceBackupClientTests(SimpleTestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('pluginhost.service_install.backup_client'),
                             'The website needs a scoped public backup client, never the deployment engine')
        from pluginhost.service_install.backup_client import BackupClient
        from pluginhost.service_install.client import target
        self.Client=BackupClient;self.target=target('local');self.installation=str(uuid.uuid4());self.identity=str(uuid.uuid4())
        self.catalog=copy.deepcopy(CATALOG)
        self.catalog['backup_control']={'protocol':1,'asynchronous':True,'configured':True,'actions':['create','resume-created'],
                                        'key_file':'must-not-reach-website'}
        self.catalog['completed_installation']={'id':self.installation,'status':'succeeded',
            'plan':{'instance_id':'owned-target','release_digest':'a'*64,'storage':{'program':'data','backup':'data'}}}
        self.binding={'actor_digest':'a'*64,'session_digest':'b'*64}
        self.row={'id':self.identity,'installation_id':self.installation,'kind':'backup','status':'succeeded','state':'succeeded',
            'phase':'complete','epoch':1,'updated_at':time.time(),'created_at':time.time(),
            'service_operation_id':str(uuid.uuid4()),'origin_current_session':True,'private_extra':'never-export'}

    def transport(self,method,values):
        if method=='catalog':return self.catalog
        if method=='backup_record':return self.row
        if method=='backup_records':return {'records':[self.row],'next_cursor':None,'active_backup_id':None}
        if method=='backup_capability':return {'supported':True,'protocol':1,'asynchronous':True,
            'installation_id':self.installation,'reason':''}
        raise AssertionError('Unexpected method')

    def test_optional_catalog_and_readonly_records_drop_unknown_private_fields(self):
        with patch('pluginhost.service_install.client.Client') as factory:
            factory.return_value.call.side_effect=self.transport
            client=self.Client(self.target)
            self.assertNotIn('must-not-reach',str(client.catalog()))
            page=client.records(self.installation,cursor=None,**self.binding)
            self.assertEqual(page['records'][0]['id'],self.identity)
            self.assertNotIn('private_extra',str(page))
            self.assertTrue(client.capability(self.installation)['supported'])

    def test_legacy_agent_is_not_sent_backup_execution_calls(self):
        from pluginhost.service_install.client import InstallationUnavailable
        self.catalog.pop('backup_control')
        with patch('pluginhost.service_install.client.Client') as factory:
            factory.return_value.call.return_value=self.catalog
            client=self.Client(self.target)
            self.assertFalse(client.capability(self.installation)['supported'])
            with self.assertRaises(InstallationUnavailable):client.create(str(uuid.uuid4()),self.installation,**self.binding)
            self.assertTrue(all(call.args[0]=='catalog' for call in factory.return_value.call.call_args_list))

    def test_wrong_installation_and_success_without_receipt_cannot_render_as_completed(self):
        from pluginhost.service_install.client import InstallationUnavailable
        with patch('pluginhost.service_install.client.Client') as factory:
            factory.return_value.call.side_effect=self.transport
            client=self.Client(self.target)
            with self.assertRaises(InstallationUnavailable):client.record(self.identity,str(uuid.uuid4()),**self.binding)
            self.row['service_operation_id']=None
            with self.assertRaises(InstallationUnavailable):client.record(self.identity,self.installation,**self.binding)
            self.row['service_operation_id']=str(uuid.uuid4());self.row['created_at']=float('nan')
            with self.assertRaises(InstallationUnavailable):client.records(self.installation,cursor=None,**self.binding)
