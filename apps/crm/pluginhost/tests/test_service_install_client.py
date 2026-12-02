import copy
import time
import uuid
from unittest.mock import patch
from django.test import SimpleTestCase, override_settings

AGENTS={'local':{'label':'本服务器','socket':'/run/siteos-owned/agent.sock','server_uid':0,'instance_id':'owned-target'}}
CATALOG={'control_protocol':1,'instance_id':'owned-target','roots':{'data':'/owned/data'},
         'releases':[{'digest':'a'*64,'version':'0.1.14','root':'/owned/data/source','required_bytes':1024}],
         'connections':{'pg':{'kind':'managed','label':'独立数据库','public_url':'https://conversation.example.invalid/'}},
         'completed_installation':None}

INVENTORY={'target_instance':'owned-target','target_id':'data','path':'/owned/data',
           'device':1,'inode':2,'mount_id':'42','total_bytes':10000,'free_bytes':9000,
           'available_inodes':100,'read_only':False,'writable_by_agent':True,'sampled_at':time.time()}


@override_settings(SITEOS_SERVICE_INSTALL_AGENTS=AGENTS)
class ServiceInstallClientTests(SimpleTestCase):
    def test_only_deployment_configured_target_is_usable(self):
        from pluginhost.service_install.client import target, configured_targets
        self.assertEqual(configured_targets()[0].label,'本服务器')
        with self.assertRaises(ValueError):target('http://metadata/')
        for changes in ({'socket':'relative.sock'},{'server_uid':True},{'server_uid':-1},{'instance_id':''}):
            with override_settings(SITEOS_SERVICE_INSTALL_AGENTS={'bad':{**AGENTS['local'],**changes}}),self.assertRaises(ValueError):
                configured_targets()

    def test_identity_and_protocol_rejected_before_queue_or_inventory(self):
        from pluginhost.service_install.client import ControlClient, target, InstallationUnavailable
        for changes in ({'instance_id':'wrong-target'},{'control_protocol':True},{'control_protocol':2}):
            with patch('pluginhost.service_install.client.Client') as factory:
                factory.return_value.call.return_value={**CATALOG,**changes}
                with self.assertRaises(InstallationUnavailable):ControlClient(target('local')).inventory()
                self.assertEqual(factory.return_value.call.call_args_list[0].args,('catalog',{}))
                self.assertEqual(factory.return_value.call.call_count,1)

    def test_catalog_exposes_approved_metadata_but_no_execution_methods(self):
        from pluginhost.service_install.client import ControlClient, target
        with patch('pluginhost.service_install.client.Client') as factory:
            factory.return_value.call.return_value=copy.deepcopy(CATALOG)
            client=ControlClient(target('local'))
            self.assertEqual(client.catalog()['instance_id'],'owned-target')
            factory.assert_called_with('/run/siteos-owned/agent.sock',server_uid=0)
            self.assertFalse(hasattr(client,'execute'))
            self.assertFalse(hasattr(client,'shell'))

    def test_inventory_is_bound_to_catalog_and_validated_before_rendering(self):
        from pluginhost.service_install.client import ControlClient, target, InstallationUnavailable
        bad_rows=[{'target_id':'unknown'}, {'path':'/unapproved'}, {'free_bytes':True},
                  {'total_bytes':-1}, {'free_bytes':10001}, {'device':'1'}, {'inode':0},
                  {'mount_id':[]}, {'available_inodes':-1}, {'read_only':'false'},
                  {'writable_by_agent':1}, {'sampled_at':float('nan')}, {'sampled_at':False}]
        for change in bad_rows:
            with self.subTest(change=change),patch('pluginhost.service_install.client.Client') as factory:
                factory.return_value.call.side_effect=[copy.deepcopy(CATALOG),[{**INVENTORY,**change}]]
                with self.assertRaises(InstallationUnavailable):ControlClient(target('local')).inventory()
        for rows in ([copy.deepcopy(INVENTORY)]*2,[{key:value for key,value in INVENTORY.items() if key!='inode'}]):
            with patch('pluginhost.service_install.client.Client') as factory:
                factory.return_value.call.side_effect=[copy.deepcopy(CATALOG),rows]
                with self.assertRaises(InstallationUnavailable):ControlClient(target('local')).inventory()

    def test_inventory_returns_only_public_storage_fields(self):
        from pluginhost.service_install.client import ControlClient, target
        with patch('pluginhost.service_install.client.Client') as factory:
            factory.return_value.call.side_effect=[copy.deepcopy(CATALOG),[{**INVENTORY,'unrecognized':'not-public'}]]
            self.assertEqual(ControlClient(target('local')).inventory(),[INVENTORY])

    def test_completed_receipt_is_scoped_and_only_public_fields_survive(self):
        from pluginhost.service_install.client import ControlClient, target, InstallationUnavailable
        receipt={'id':str(uuid.uuid4()),'status':'succeeded','extra':'discard',
            'plan':{'instance_id':'owned-target','release_digest':'a'*64,'storage':{'program':'data'},'extra':'discard'}}
        with patch('pluginhost.service_install.client.Client') as factory:
            factory.return_value.call.return_value={**CATALOG,'completed_installation':receipt}
            result=ControlClient(target('local')).catalog()['completed_installation']
        self.assertNotIn('extra',result);self.assertNotIn('extra',result['plan'])
        for bad in (True,{**receipt,'status':'running'},
                    {**receipt,'plan':{**receipt['plan'],'instance_id':'other-target'}},
                    {**receipt,'plan':{**receipt['plan'],'storage':{'program':'not-approved'}}}):
            with self.subTest(receipt=bad),patch('pluginhost.service_install.client.Client') as factory:
                factory.return_value.call.return_value={**CATALOG,'completed_installation':bad}
                with self.assertRaises(InstallationUnavailable):ControlClient(target('local')).catalog()
