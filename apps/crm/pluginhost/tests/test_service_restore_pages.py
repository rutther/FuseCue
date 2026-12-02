import time
import uuid
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.shortcuts import render
from django.test import Client,TransactionTestCase,override_settings
from django.conf import settings
from pluginhost.tests.test_service_install_client import AGENTS
from pluginhost.service_install.client import InstallationUnavailable


@override_settings(SITEOS_SERVICE_INSTALL_AGENTS=AGENTS,SITEOS_PLUGIN_DEPLOYMENT_OPERATOR_GROUPS=())
class IndependentRestoreProtocolPageTests(TransactionTestCase):
    """Keep the real page and every peer parser; replace only the Unix transport."""
    def _fixture_teardown(self):self.assertTrue(settings.SITEOS_SERVICE_CONNECTOR_TEST)

    def test_approved_source_without_local_install_reaches_actual_activation_context(self):
        import copy
        from pluginhost.tests.test_service_install_client import CATALOG
        actor=get_user_model().objects.create_user('source-protocol-'+uuid.uuid4().hex,is_staff=True,is_superuser=True)
        self.client.force_login(actor)
        installation,identity,backup,receipt=(str(uuid.uuid4()) for _ in range(4))
        catalog=copy.deepcopy(CATALOG);catalog['completed_installation']=None
        catalog['restore_control']={'protocol':1,'asynchronous':True,'configured':True,'execution_ready':True,
            'actions':['create','reconcile-original','activate-local','reconcile-activation'],
            'reference':{'kind':'published_upgrade_backup_v1','installation_id':installation,
                'business_instance_id':'owned-target','source_deployment_id':'published-source'}}
        row={'id':identity,'installation_id':installation,'source_backup_id':backup,'kind':'restore',
            'target_id':'empty0','deployment_id':'owned-restored-target','status':'awaiting_activation',
            'state':'awaiting_activation','phase':'verified','epoch':1,'created_at':1700000000,
            'updated_at':1700000000,'service_operation_id':receipt}
        def transport(method,values):
            if method=='catalog':return catalog
            if method=='restore_records':return {'records':[row],'next_cursor':None,'active_restore_id':identity}
            if method=='restore_record':return row
            if method in ('restore_resume_latest','restore_activation_latest'):return None
            if method=='restore_activation_capability':return {'protocol':1,'asynchronous':True,
                'restore_id':identity,'installation_id':installation,'supported':True,'reconcile_supported':False,
                'root_epoch':1,'reason':'','application_supported':False,'application_url':''}
            raise AssertionError('A read-only GET must not execute '+method)
        with patch('pluginhost.service_install.client.Client') as wire,patch(
                'pluginhost.service_install.views._render',side_effect=lambda request,template,values=None,status=200:
                    render(request,'pluginhost/service_install/'+template+'.html',values or {},status=status)):
            wire.return_value.call.side_effect=transport
            history='/admin/system/plugins/services/local/restores/'
            self.assertContains(self.client.get(history),'查看原任务')
            page=self.client.get(history+identity+'/')
            self.assertContains(page,'仅启用本地使用')
            self.assertContains(page,backup)
            self.assertNotContains(page,'查看来源备份</a>')
            catalog['restore_control']['reference']['installation_id']=str(uuid.uuid4())
            self.assertEqual(self.client.get(history+identity+'/').status_code,503)


@override_settings(SITEOS_SERVICE_INSTALL_AGENTS=AGENTS,SITEOS_PLUGIN_DEPLOYMENT_OPERATOR_GROUPS=())
class ServiceRestorePageTests(TransactionTestCase):
    def _fixture_teardown(self):self.assertTrue(settings.SITEOS_SERVICE_CONNECTOR_TEST)

    def test_independent_restore_history_and_detail_use_a_source_reference_without_a_local_installation(self):
        reference={'kind':'published_upgrade_backup_v1','installation_id':self.installation,
            'business_instance_id':'owned-target','source_deployment_id':'published-source'}
        self.backups.catalog.return_value={'completed_installation':None,'restore_control':{'reference':reference}}
        self.remote.record.return_value={**self.row,'status':'awaiting_activation','phase':'verified','epoch':1,
            'service_operation_id':str(uuid.uuid4())}
        self.assertEqual(self.client.get(self.history).status_code,200)
        page=self.client.get(self.history+self.identity+'/')
        self.assertEqual(page.status_code,200)
        self.assertNotContains(page,'查看来源备份</a>')
        self.assertContains(page,self.backup)
        self.remote.create.assert_not_called()
        self.activation.submit.assert_not_called()

    def setUp(self):
        self.actor=get_user_model().objects.create_user('restore-'+uuid.uuid4().hex,is_staff=True,is_superuser=True)
        self.client.force_login(self.actor);self.installation=str(uuid.uuid4());self.backup=str(uuid.uuid4());self.identity=str(uuid.uuid4())
        self.start='/admin/system/plugins/services/local/backups/'+self.backup+'/restore/'
        self.history='/admin/system/plugins/services/local/restores/'
        self.enterContext(patch('pluginhost.service_install.views._render',side_effect=lambda request,template,values=None,status=200:
            render(request,'pluginhost/service_install/'+template+'.html',values or {},status=status)))
        factory=self.enterContext(patch('pluginhost.service_install.backup_client.BackupClient'));self.backups=factory.return_value
        self.backups.catalog.return_value={'completed_installation':{'id':self.installation}}
        self.backups.record.return_value={'id':self.backup,'installation_id':self.installation,'kind':'backup',
            'status':'succeeded','state':'succeeded','phase':'complete','created_at':1700000000,'updated_at':1700000000,
            'service_operation_id':str(uuid.uuid4())}
        self.factory=self.enterContext(patch('pluginhost.service_install.restore_client.RestoreClient'));self.remote=self.factory.return_value
        self.remote.capability.return_value={'supported':True,'reason':'','targets':[{'id':'empty0','label':'隔离还原目标',
            'deployment_id':'owned-restore0','expires_at':time.time()+300}]}
        self.row={'id':self.identity,'installation_id':self.installation,'source_backup_id':self.backup,
            'target_id':'empty0','deployment_id':'owned-restore0','status':'queued','phase':'queued','epoch':0,
            'created_at':1700000000,'updated_at':1700000000,'service_operation_id':None}
        self.remote.restore_key.return_value=None;self.remote.create.return_value=self.row
        self.remote.record.return_value=self.row
        self.remote.reconcile_available.return_value=False
        self.remote.followup_latest.return_value=None
        self.remote.records.return_value={'records':[self.row],'next_cursor':None,'active_restore_id':self.identity}
        self.activation_factory=self.enterContext(patch('pluginhost.service_install.activation_client.ActivationClient'))
        self.activation=self.activation_factory.return_value
        self.activation.available.return_value=False;self.activation.latest.return_value=None
        self.activation.followup_latest.return_value=None;self.activation.by_key.return_value=None

    def intent(self):
        result=self.client.post(self.start+'review/',{'target_id':'empty0'})
        self.assertEqual(result.status_code,200)
        return result.context['intent']

    def test_select_review_confirm_and_status_preserve_real_task(self):
        self.assertContains(self.client.get(self.start),'选择还原目标')
        intent=self.intent();self.remote.create.assert_not_called()
        submitted=self.client.post(self.start+'create/',{'intent':intent,'confirmed':'yes'})
        self.assertEqual(submitted.status_code,302);self.assertEqual(submitted['Location'],self.history+self.identity+'/')
        self.assertContains(self.client.get(submitted['Location']),'还原已排队')
        self.remote.record.return_value={**self.row,'status':'awaiting_activation','phase':'verified','epoch':1,'service_operation_id':str(uuid.uuid4())}
        result=self.client.get(submitted['Location'])
        self.assertContains(result,'数据已还原，等待启用');self.assertContains(result,'尚未启动')
        self.assertNotContains(result,'>启用服务<')

    def test_lost_response_and_expired_intent_recover_same_key_only(self):
        with patch('django.core.signing.time.time',return_value=1000):intent=self.intent()
        self.assertEqual(self.client.post(self.start+'create/',{'intent':intent,'confirmed':'yes'}).status_code,400)
        self.remote.create.assert_not_called();self.remote.restore_key.return_value=self.row
        self.assertEqual(self.client.post(self.start+'create/',{'intent':intent,'confirmed':'yes'}).status_code,302)
        self.remote.create.assert_not_called()
        self.remote.restore_key.return_value=None;intent=self.intent()
        self.remote.create.side_effect=InstallationUnavailable('secret-path')
        result=self.client.post(self.start+'create/',{'intent':intent,'confirmed':'yes'})
        self.assertEqual(result.status_code,503);self.assertContains(result,intent,status_code=503)
        self.assertNotContains(result,'secret-path',status_code=503)
        self.remote.restore_key.return_value=self.row
        self.assertEqual(self.client.post(self.start+'create/',{'intent':intent,'confirmed':'yes'}).status_code,302)
        self.assertEqual(self.remote.create.call_count,1)

    def test_permissions_csrf_changed_session_and_unknown_fields_refuse(self):
        intent=self.intent();protected=Client(enforce_csrf_checks=True);protected.force_login(self.actor)
        self.assertEqual(protected.post(self.start+'create/',{'intent':intent,'confirmed':'yes'}).status_code,403)
        self.assertEqual(self.client.post(self.start+'create/',{'intent':intent}).status_code,400)
        self.assertEqual(self.client.post(self.start+'create/',{'intent':intent,'confirmed':'yes','path':'/unapproved'}).status_code,400)
        self.client.logout();self.client.force_login(self.actor)
        self.assertEqual(self.client.post(self.start+'create/',{'intent':intent,'confirmed':'yes'}).status_code,400)
        get_user_model().objects.filter(pk=self.actor.pk).update(is_superuser=False)
        self.factory.reset_mock();self.assertEqual(self.client.get(self.start).status_code,403)
        self.factory.assert_not_called();self.remote.create.assert_not_called()

    def test_history_and_unavailable_do_not_claim_an_empty_or_completed_service(self):
        self.assertContains(self.client.get(self.history),'查看原任务')
        self.remote.records.side_effect=InstallationUnavailable('private-path')
        result=self.client.get(self.history);self.assertEqual(result.status_code,503)
        self.assertNotContains(result,'尚无还原记录',status_code=503)

    def test_current_session_confirmed_followup_lost_reply_uses_same_original_key(self):
        self.remote.reconcile_available.return_value=True
        self.remote.record.return_value={**self.row,'status':'needs_recovery','phase':'inspect_required','epoch':2}
        self.remote.followup_key.return_value=None
        followup={'id':str(uuid.uuid4()),'restore_id':self.identity,'installation_id':self.installation,
            'status':'queued','action':'reconcile_original','expected_epoch':2}
        self.remote.reconcile.return_value=followup
        url=self.history+self.identity+'/'
        page=self.client.get(url);self.assertContains(page,'核对并处理原任务');intent=page.context['followup_intent']
        self.assertEqual(self.client.post(url+'reconcile/',{'intent':intent}).status_code,400)
        self.remote.reconcile.assert_not_called()
        self.remote.reconcile.side_effect=InstallationUnavailable('private-canary')
        failed=self.client.post(url+'reconcile/',{'intent':intent,'confirmed':'yes'})
        self.assertEqual(failed.status_code,503);self.assertContains(failed,intent,status_code=503)
        self.assertNotContains(failed,'private-canary',status_code=503)
        self.remote.followup_key.return_value=followup
        found=self.client.post(url+'reconcile/',{'intent':intent,'confirmed':'yes'})
        self.assertEqual(found.status_code,302);self.assertEqual(found['Location'],url)
        self.assertEqual(self.remote.reconcile.call_count,1)
        self.remote.followup_latest.return_value=followup
        self.assertContains(self.client.get(url),'核对已排队')

    def test_new_login_can_see_previous_followup_without_reusing_its_confirmation(self):
        self.remote.reconcile_available.return_value=True
        self.remote.record.return_value={**self.row,'status':'needs_recovery','phase':'inspect_required','epoch':2}
        self.remote.followup_latest.return_value=None
        url=self.history+self.identity+'/'
        intent=self.client.get(url).context['followup_intent']
        self.client.logout();self.client.force_login(self.actor)
        self.assertEqual(self.client.post(url+'reconcile/',{'intent':intent,'confirmed':'yes'}).status_code,400)
        self.remote.reconcile.assert_not_called()
        self.remote.followup_latest.return_value={'id':str(uuid.uuid4()),'status':'running','restore_id':self.identity}
        page=self.client.get(url);self.assertContains(page,'正在核对原任务')
        self.assertNotContains(page,'name="confirmed"')

    def test_local_enabled_and_unknown_activation_are_not_old_restore_failure(self):
        url=self.history+self.identity+'/'
        self.remote.record.return_value={**self.row,'status':'awaiting_cutover','phase':'local_enabled','epoch':2}
        self.assertContains(self.client.get(url),'本地已启用，等待业务切换')
        self.remote.reconcile_available.return_value=True
        self.remote.record.return_value={**self.row,'status':'needs_recovery','phase':'activation_inspect_required','epoch':3}
        page=self.client.get(url)
        self.assertContains(page,'启用结果待核对')
        self.assertNotContains(page,'核对并处理原任务</button>')

    def activation_ready(self,*,recover=False):
        self.activation.available.return_value=True
        self.remote.record.return_value={**self.row,'status':'needs_recovery' if recover else 'awaiting_activation',
            'phase':'activation_inspect_required' if recover else 'verified','epoch':3 if recover else 1,
            'service_operation_id':str(uuid.uuid4())}
        self.activation.capability.return_value={'supported':not recover,'reconcile_supported':recover,'root_epoch':3 if recover else 1}
        queued={'id':str(uuid.uuid4()),'restore_id':self.identity,'installation_id':self.installation,
            'status':'queued','expected_epoch':3 if recover else 1}
        if recover:
            self.activation.latest.return_value={**queued,'status':'needs_recovery'}
            queued['action']='reconcile_activation'
        self.activation.activate.return_value=queued
        return self.history+self.identity+'/'

    def test_local_activation_confirmation_queues_without_executing_and_lost_reply_uses_same_intent(self):
        url=self.activation_ready();page=self.client.get(url)
        self.assertContains(page,'仅启用本地使用');self.activation.activate.assert_not_called()
        intent=page.context['activation_intent']
        self.assertEqual(self.client.post(url+'activate/',{'intent':intent}).status_code,400)
        self.activation.activate.side_effect=InstallationUnavailable('private-canary')
        result=self.client.post(url+'activate/',{'intent':intent,'confirmed':'yes'})
        self.assertEqual(result.status_code,503);self.assertContains(result,intent,status_code=503)
        self.assertNotContains(result,'private-canary',status_code=503)
        self.activation.by_key.return_value=self.activation.activate.return_value
        result=self.client.post(url+'activate/',{'intent':intent,'confirmed':'yes'})
        self.assertEqual(result.status_code,302);self.assertEqual(result['Location'],url)
        self.assertEqual(self.activation.activate.call_count,1)
        self.activation.latest.return_value=self.activation.activate.return_value
        self.assertEqual(self.client.get(url).context['title'],'本地启用已排队')
        self.client.logout();self.client.force_login(self.actor)
        self.assertEqual(self.client.post(url+'activate/',{'intent':intent,'confirmed':'yes'}).status_code,400)

    def test_activation_readback_has_separate_action_and_shows_pending_current_request(self):
        url=self.activation_ready(recover=True);page=self.client.get(url)
        self.assertContains(page,'核对原启用结果');self.assertNotContains(page,'核对并处理原任务</button>')
        intent=page.context['activation_intent']
        result=self.client.post(url+'activation-reconcile/',{'intent':intent,'confirmed':'yes'})
        self.assertEqual(result.status_code,302)
        self.assertTrue(self.activation.activate.call_args.kwargs['reconcile'])
        self.activation.followup_latest.return_value=self.activation.activate.return_value
        self.assertNotContains(self.client.get(url),'name="confirmed"')

    def test_local_application_uses_separate_confirmation_and_shows_ready_entry(self):
        url=self.activation_ready()
        self.remote.record.return_value={**self.row,'status':'awaiting_cutover','phase':'local_enabled','epoch':2}
        self.activation.capability.return_value={'supported':False,'reconcile_supported':False,'root_epoch':2,
            'application_supported':True,'application_url':''}
        page=self.client.get(url);self.assertContains(page,'启动本地验证服务')
        intent=page.context['activation_intent']
        self.activation.activate.return_value={'id':str(uuid.uuid4()),'restore_id':self.identity,
            'installation_id':self.installation,'status':'queued','expected_epoch':2,'action':'start_local'}
        self.assertEqual(self.client.post(url+'start-local-app/',{'intent':intent,'confirmed':'yes'}).status_code,302)
        self.assertTrue(self.activation.activate.call_args.kwargs['application'])
        self.activation.followup_latest.return_value=self.activation.activate.return_value
        page=self.client.get(url);self.assertContains(page,'本地应用启动已排队')
        self.assertNotContains(page,'name="confirmed"')
        self.activation.followup_latest.return_value={**self.activation.activate.return_value,'status':'succeeded'}
        self.remote.record.return_value={**self.row,'status':'awaiting_cutover','phase':'local_ready','epoch':3}
        self.activation.capability.return_value={'supported':False,'reconcile_supported':False,'root_epoch':3,
            'application_supported':False,'application_url':'http://127.0.0.1:19071/'}
        self.assertContains(self.client.get(url),'进入本地会话')
