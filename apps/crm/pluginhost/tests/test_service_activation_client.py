import time
import uuid
from unittest.mock import patch
from django.test import SimpleTestCase,override_settings
from pluginhost.tests import test_service_restore_client as fixture
from pluginhost.tests.test_service_install_client import AGENTS
from pluginhost.service_install.client import InstallationUnavailable,target


@override_settings(SITEOS_SERVICE_INSTALL_AGENTS=AGENTS)
class ServiceActivationClientTests(SimpleTestCase):
    def setUp(self):
        fixture.ServiceRestoreClientTests.setUp(self)
        self.catalog['restore_control']['actions']=['create','reconcile-original','activate-local','reconcile-activation']
        self.capability={'protocol':1,'asynchronous':True,'installation_id':self.installation,'restore_id':self.identity,
            'supported':True,'reconcile_supported':False,'root_epoch':1,'reason':''}
        self.activation={'id':str(uuid.uuid4()),'restore_id':self.identity,'installation_id':self.installation,
            'service_operation_id':self.row['service_operation_id'],'native_epoch':1,'expected_epoch':1,
            'status':'queued','epoch':0,'error_code':'','created_at':time.time(),'updated_at':time.time(),
            'expires_at':time.time()+300,'root_state':'awaiting_activation','root_epoch':1,'result':None,
            'local_enabled':False,'channels_changed':False,'private_canary':'never-export'}

    def activation_transport(self,method,values):
        if method=='restore_activation_capability':return self.capability
        if method in ('restore_activate_local','restore_activation_key','restore_activation_latest'):return self.activation
        return fixture.ServiceRestoreClientTests.transport(self,method,values)

    def test_activation_metadata_is_scoped_allowlisted_and_queue_returns_fact_only(self):
        from pluginhost.service_install.activation_client import ActivationClient
        with patch('pluginhost.service_install.client.Client') as factory:
            factory.return_value.call.side_effect=self.activation_transport;c=ActivationClient(target('local'))
            self.assertTrue(c.available(self.installation))
            self.assertTrue(c.capability(self.identity,self.installation,**self.binding)['supported'])
            row=c.activate('activation-client-key-01',self.identity,self.installation,1,**self.binding)
            self.assertEqual(row['status'],'queued');self.assertFalse(row['local_enabled']);self.assertNotIn('private_canary',row)
            for change in ({'installation_id':str(uuid.uuid4())},{'channels_changed':True},{'local_enabled':True},{'native_epoch':True}):
                with self.subTest(change=change):
                    old=self.activation;self.activation={**old,**change}
                    with self.assertRaises(InstallationUnavailable):c.latest(self.identity,self.installation,**self.binding)
                    self.activation=old

    def test_old_restore_followup_history_remains_readable_after_local_activation(self):
        from pluginhost.service_install.restore_client import followup_record
        result={**self.row,'status':'awaiting_cutover','state':'awaiting_cutover','phase':'local_enabled','epoch':4}
        follow={'id':str(uuid.uuid4()),'restore_id':self.identity,'installation_id':self.installation,
            'action':'reconcile_original','status':'succeeded','epoch':1,'expected_epoch':2,'error_code':'',
            'created_at':time.time(),'updated_at':time.time(),'expires_at':time.time()+300,'result':result}
        self.assertEqual(followup_record(follow,self.installation,self.identity)['result']['status'],'awaiting_cutover')
        self.assertEqual(followup_record({**follow,'action':'reconcile_activation'},self.installation,self.identity)['action'],'reconcile_activation')

    def test_local_application_followup_is_distinct_and_requires_bound_health_receipt(self):
        from pluginhost.service_install.restore_client import followup_record
        result={**self.row,'status':'awaiting_cutover','state':'awaiting_cutover','phase':'local_ready','epoch':3}
        application={'container_id':'1'*64,'loopback_port':19071,
            'health':{'status':'ready','instance_id':'original-business','release_digest':'a'*64}}
        follow={'id':str(uuid.uuid4()),'restore_id':self.identity,'installation_id':self.installation,
            'action':'start_local','status':'succeeded','epoch':1,'expected_epoch':2,'error_code':'',
            'created_at':time.time(),'updated_at':time.time(),'expires_at':time.time()+300,
            'result':result,'application':application}
        self.assertEqual(followup_record(follow,self.installation,self.identity)['application'],application)
        for changes in ({'application':None},{'application':{**application,'container_id':'wrong'}},
                {'result':{**result,'phase':'local_enabled'}}):
            with self.subTest(changes=changes),self.assertRaises(InstallationUnavailable):
                followup_record({**follow,**changes},self.installation,self.identity)
