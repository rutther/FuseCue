import copy
import time
import uuid
from unittest.mock import patch
from django.test import SimpleTestCase,override_settings
from pluginhost.tests.test_service_install_client import AGENTS,CATALOG
from pluginhost.service_install.client import ControlClient,target,InstallationUnavailable


def recovery_row(operation_id,*,kind='review',status='succeeded'):
    row={'id':str(uuid.uuid4()),'operation_id':operation_id,'kind':kind,'status':status,'epoch':1,
         'error_code':'','created_at':time.time(),'updated_at':time.time(),'result':None,'private_extra':'must-discard'}
    if status=='succeeded':
        row['result']={'id':str(uuid.uuid4()),'operation_id':operation_id,'token':'owned-private-review-canary',
            'epoch':1,'expires_at':time.time()+300,'summary':{'migrations_complete':True,'initialization':'initialized'}} if kind=='review' else {
            'operation_id':operation_id,'receipt':str(uuid.uuid4()),'state':'queued','newly_queued':True,'snapshot_digest':'a'*64}
    return row


@override_settings(SITEOS_SERVICE_INSTALL_AGENTS=AGENTS)
class ServiceRecoveryClientTests(SimpleTestCase):
    def setUp(self):
        self.operation_id=str(uuid.uuid4());self.binding={'actor_digest':'c'*64,'session_digest':'d'*64}
        self.catalog={**copy.deepcopy(CATALOG),'recovery_control':{'protocol':1,'asynchronous':True},
            'active_installation':{'id':self.operation_id,'status':'needs_recovery','phase':'initialize','epoch':1,
                'updated_at':1,'error_code':'installation_failed','plan':{'instance_id':'owned-target',
                'release_digest':'a'*64,'storage':{'program':'data'},'private_extra':'must-discard'}}}

    def test_catalog_keeps_validated_optional_control_and_active_original_without_extra_data(self):
        with patch('pluginhost.service_install.client.Client') as factory:
            factory.return_value.call.return_value=self.catalog
            result=ControlClient(target('local')).catalog()
        self.assertEqual(result['recovery_control'],{'protocol':1,'asynchronous':True})
        self.assertEqual(result['active_installation']['id'],self.operation_id)
        self.assertNotIn('private_extra',str(result))
        for change in ({'protocol':True,'asynchronous':True},{'protocol':1,'asynchronous':'true'}):
            with self.subTest(change=change),patch('pluginhost.service_install.client.Client') as factory:
                factory.return_value.call.return_value={**self.catalog,'recovery_control':change}
                with self.assertRaises(InstallationUnavailable):ControlClient(target('local')).catalog()

    def test_legacy_agent_does_not_get_new_recovery_calls(self):
        with patch('pluginhost.service_install.client.Client') as factory:
            factory.return_value.call.return_value=copy.deepcopy(CATALOG)
            client=ControlClient(target('local'))
            self.assertFalse(client.recovery_capability(self.operation_id)['supported'])
            with self.assertRaises(InstallationUnavailable):client.recovery_review('owned-key-12345678',self.operation_id,**self.binding)
            self.assertTrue(all(call.args[0]=='catalog' for call in factory.return_value.call.call_args_list))

    def test_known_unsupported_adapter_reports_disabled_without_protocol_error(self):
        reply={'protocol':1,'asynchronous':True,'operation_id':self.operation_id,'supported':False,'reason':'adapter_unavailable'}
        with patch('pluginhost.service_install.client.Client') as factory:
            factory.return_value.call.side_effect=lambda method,values:self.catalog if method=='catalog' else reply
            result=ControlClient(target('local')).recovery_capability(self.operation_id)
            self.assertEqual(result,{'supported':False,'reason':'adapter_unavailable'})

    def test_foreign_or_nonactive_catalog_record_is_refused(self):
        active=self.catalog['active_installation']
        for change in ({'status':'succeeded'},{'epoch':True},{'plan':{**active['plan'],'instance_id':'other'}}):
            with self.subTest(change=change),patch('pluginhost.service_install.client.Client') as factory:
                factory.return_value.call.return_value={**self.catalog,'active_installation':{**active,**change}}
                with self.assertRaises(InstallationUnavailable):ControlClient(target('local')).catalog()

    def test_request_reply_is_bound_to_original_operation_and_only_known_fields_survive(self):
        row=recovery_row(self.operation_id)
        with patch('pluginhost.service_install.client.Client') as factory:
            factory.return_value.call.side_effect=lambda method,values:self.catalog if method=='catalog' else row
            client=ControlClient(target('local'))
            result=client.recovery_request(row['id'],operation_id=self.operation_id,**self.binding)
            self.assertNotIn('private_extra',str(result));self.assertEqual(result['result']['token'],row['result']['token'])
            row['operation_id']=str(uuid.uuid4())
            with self.assertRaises(InstallationUnavailable):client.recovery_request(row['id'],operation_id=self.operation_id,**self.binding)

    def test_confirmation_fetches_private_token_server_side_and_refuses_foreign_request_before_action(self):
        review=recovery_row(self.operation_id);confirmation=recovery_row(self.operation_id,kind='confirm')
        with patch('pluginhost.service_install.client.Client') as factory:
            def wire(method,values):return self.catalog if method=='catalog' else review if method=='recovery_request' else confirmation
            factory.return_value.call.side_effect=wire;client=ControlClient(target('local'))
            result=client.recovery_confirm('owned-confirm-key-123',review['id'],operation_id=self.operation_id,**self.binding)
            self.assertEqual(result['result']['state'],'queued');self.assertNotIn('token',str(result))
            calls=[call for call in factory.return_value.call.call_args_list if call.args[0]=='recovery_confirm']
            self.assertEqual(calls[0].args[1]['token'],review['result']['token'])
            factory.return_value.call.reset_mock();review['operation_id']=str(uuid.uuid4())
            with self.assertRaises(InstallationUnavailable):client.recovery_confirm('owned-confirm-key-123',review['id'],operation_id=self.operation_id,**self.binding)
            self.assertFalse(any(call.args[0]=='recovery_confirm' for call in factory.return_value.call.call_args_list))
