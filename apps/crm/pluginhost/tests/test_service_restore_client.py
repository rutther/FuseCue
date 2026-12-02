import copy
import time
import uuid
from unittest.mock import patch
from django.test import SimpleTestCase,override_settings
from pluginhost.tests.test_service_install_client import AGENTS,CATALOG
from pluginhost.service_install.client import InstallationUnavailable,target


@override_settings(SITEOS_SERVICE_INSTALL_AGENTS=AGENTS)
class ServiceRestoreClientTests(SimpleTestCase):
    def test_local_enabled_metadata_requires_its_receipt_and_exact_state(self):
        from pluginhost.service_install.restore_client import restore_record
        row={**self.row,'status':'awaiting_cutover','state':'awaiting_cutover','phase':'local_enabled','epoch':2}
        self.assertEqual(restore_record(row,self.installation)['status'],'awaiting_cutover')
        for changed in ({'phase':'verified'},{'service_operation_id':None},{'epoch':0}):
            with self.subTest(changed=changed),self.assertRaises(InstallationUnavailable):
                restore_record({**row,**changed},self.installation)

    def setUp(self):
        self.installation=str(uuid.uuid4());self.backup=str(uuid.uuid4());self.identity=str(uuid.uuid4())
        self.binding={'actor_digest':'a'*64,'session_digest':'b'*64}
        self.catalog=copy.deepcopy(CATALOG)
        self.catalog['completed_installation']={'id':self.installation,'status':'succeeded',
            'plan':{'instance_id':'owned-target','release_digest':'a'*64,'storage':{'program':'data','backup':'data'}}}
        self.catalog['restore_control']={'protocol':1,'asynchronous':True,'configured':True,'execution_ready':True,
            'actions':['create'],'targets':[],'private_path':'must-not-export'}
        self.row={'id':self.identity,'installation_id':self.installation,'source_backup_id':self.backup,
            'target_id':'empty0','deployment_id':'owned-restore0','kind':'restore','status':'awaiting_activation',
            'state':'awaiting_activation','phase':'verified','epoch':1,'created_at':time.time(),'updated_at':time.time(),
            'service_operation_id':str(uuid.uuid4()),'origin_current_session':True,'private_extra':'never-export'}

    def transport(self,method,values):
        if method=='catalog':return self.catalog
        if method in ('restore_record','restore_create'):return self.row
        if method=='restore_records':return {'records':[self.row],'next_cursor':None,'active_restore_id':self.identity}
        if method=='restore_request_key':return self.row
        if method=='backup_record':return {'id':self.backup,'installation_id':self.installation,'kind':'backup',
            'status':'succeeded','state':'succeeded','phase':'complete','epoch':1,'created_at':time.time(),
            'updated_at':time.time(),'service_operation_id':str(uuid.uuid4())}
        if method=='restore_capability':return {'protocol':1,'asynchronous':True,'source_backup_id':self.backup,
            'supported':True,'reason':'','targets':[{'id':'empty0','label':'隔离还原目标','deployment_id':'owned-restore0',
            'expires_at':time.time()+300,'roots':'must-not-export'}]}
        raise AssertionError(method)

    def test_read_scope_and_public_metadata_drop_private_fields(self):
        from pluginhost.service_install.restore_client import RestoreClient
        with patch('pluginhost.service_install.client.Client') as factory:
            factory.return_value.call.side_effect=self.transport;c=RestoreClient(target('local'))
            self.assertNotIn('must-not-export',str(c.catalog()))
            r=c.record(self.identity,self.installation,**self.binding)
            self.assertEqual(r['status'],'awaiting_activation');self.assertNotIn('private_extra',r)
            page=c.records(self.installation,cursor=None,**self.binding)
            self.assertEqual(page['records'][0]['id'],self.identity)
            cap=c.capability(self.backup,self.installation,**self.binding)
            self.assertNotIn('must-not-export',str(cap))

    def test_independent_restore_reference_scopes_records_without_claiming_a_local_installation(self):
        from pluginhost.service_install.restore_client import RestoreClient
        self.catalog['completed_installation']=None
        self.catalog['restore_control']['reference']={'kind':'published_upgrade_backup_v1',
            'installation_id':self.installation,'business_instance_id':'owned-target','source_deployment_id':'published-source'}
        self.catalog['restore_control']['actions'].append('reconcile-original')
        with patch('pluginhost.service_install.client.Client') as factory:
            factory.return_value.call.side_effect=self.transport;c=RestoreClient(target('local'))
            self.assertIsNone(c.catalog()['completed_installation'])
            self.assertEqual(c.records(self.installation,cursor=None,**self.binding)['records'][0]['id'],self.identity)
            self.assertTrue(c.reconcile_available(self.installation))
            self.catalog['restore_control']['reference']['installation_id']=str(uuid.uuid4())
            with self.assertRaises(InstallationUnavailable):c.record(self.identity,self.installation,**self.binding)
            with self.assertRaises(InstallationUnavailable):c.reconcile_available(self.installation)

    def test_wrong_scope_missing_receipt_and_legacy_agent_refuse_before_create(self):
        from pluginhost.service_install.restore_client import RestoreClient
        with patch('pluginhost.service_install.client.Client') as factory:
            factory.return_value.call.side_effect=self.transport;c=RestoreClient(target('local'))
            with self.assertRaises(InstallationUnavailable):c.create('restore-client-key-00001',str(uuid.uuid4()),'empty0',self.installation,**self.binding)
            self.assertFalse(any(call.args[0]=='restore_create' for call in factory.return_value.call.call_args_list))
            self.row['service_operation_id']=None
            with self.assertRaises(InstallationUnavailable):c.record(self.identity,self.installation,**self.binding)
            self.catalog.pop('restore_control')
            self.assertEqual(c.capability(self.backup,self.installation,**self.binding)['reason'],'agent_upgrade_required')

    def test_current_authority_followup_is_bound_and_metadata_is_allowlisted(self):
        from pluginhost.service_install.restore_client import RestoreClient
        self.catalog['restore_control']['actions'].append('reconcile-original')
        self.row={**self.row,'status':'needs_recovery','state':'needs_recovery','phase':'inspect_required','epoch':2,'service_operation_id':None}
        audit={'id':str(uuid.uuid4()),'restore_id':self.identity,'installation_id':self.installation,'action':'reconcile_original',
            'status':'queued','epoch':0,'expected_epoch':2,'error_code':'','created_at':time.time(),'updated_at':time.time(),
            'expires_at':time.time()+300,'result':None,'private_extra':'never-export'}
        def transport(method,values):
            if method in ('restore_reconcile_original','restore_resume_key','restore_resume_latest'):return audit
            return self.transport(method,values)
        with patch('pluginhost.service_install.client.Client') as factory:
            factory.return_value.call.side_effect=transport;c=RestoreClient(target('local'))
            self.assertTrue(c.reconcile_available(self.installation))
            row=c.reconcile('followup-test-key-00001',self.identity,self.installation,2,**self.binding)
            self.assertEqual(row['expected_epoch'],2);self.assertNotIn('private_extra',row)
            self.assertEqual(c.followup_key('followup-test-key-00001',self.identity,self.installation,2,**self.binding)['id'],audit['id'])
            with self.assertRaises(InstallationUnavailable):c.followup_key('followup-test-key-00001',self.identity,self.installation,3,**self.binding)
            with self.assertRaises(ValueError):c.reconcile('followup-test-key-00002',self.identity,self.installation,3,**self.binding)
            self.assertEqual(sum(call.args[0]=='restore_reconcile_original' for call in factory.return_value.call.call_args_list),1)
            audit['status']='succeeded'
            with self.assertRaises(InstallationUnavailable):c.followup_latest(self.identity,self.installation,**self.binding)
