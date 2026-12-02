import copy
import time
import uuid
from unittest.mock import patch
from django.conf import settings
from django.contrib.auth import get_user_model
from django.shortcuts import render
from django.test import TransactionTestCase,override_settings,Client
from pluginhost.models import ServiceInstallRequest
from pluginhost.service_install.requests import prepare
from pluginhost.tests.test_service_install_client import AGENTS,CATALOG
from pluginhost.tests.test_service_recovery_client import recovery_row


@override_settings(SITEOS_SERVICE_INSTALL_AGENTS=AGENTS,SITEOS_PLUGIN_DEPLOYMENT_OPERATOR_GROUPS=())
class ServiceRecoveryPageTests(TransactionTestCase):
    def _fixture_teardown(self):self.assertTrue(settings.SITEOS_SERVICE_CONNECTOR_TEST)

    def setUp(self):
        self.actor=get_user_model().objects.create_user('recovery-'+uuid.uuid4().hex,is_staff=True,is_superuser=True)
        self.client.force_login(self.actor)
        self.record=prepare(self.actor,identity=uuid.uuid4(),target_key='local',plan={
            'instance_id':'owned-target','release_digest':'a'*64,'storage':{'program':'data'},'database_mode':'managed'})
        self.op=str(uuid.uuid4())
        ServiceInstallRequest.objects.filter(pk=self.record.pk).update(state='needs_recovery',remote_id=self.op,
            remote_status='needs_recovery',remote_phase='initialize')
        self.base='/admin/system/plugins/services/requests/'+str(self.record.pk)+'/'
        def content(request,template,values=None,*,status=200):
            return render(request,'pluginhost/service_install/'+template+'.html',values or {},status=status)
        self.enterContext(patch('pluginhost.service_install.views._render',side_effect=content))
        self.remote=self.enterContext(patch('pluginhost.service_install.recovery.ControlClient')).return_value
        self.enterContext(patch('pluginhost.service_install.requests.ControlClient',return_value=self.remote))
        self.enterContext(patch('pluginhost.service_install.views.ControlClient',return_value=self.remote))
        self.remote.operation.return_value={'id':self.op,'status':'needs_recovery','phase':'initialize','epoch':1,
            'error_code':'installation_failed','plan':self.record.plan}
        self.remote.recovery_capability.return_value={'supported':True,'reason':''}
        self.review=recovery_row(self.op)
        self.remote.recovery_review.return_value=self.review
        self.remote.recovery_request.return_value=self.review
        self.remote.catalog.return_value=copy.deepcopy(CATALOG)

    def start(self):
        page=self.client.get(self.base)
        return self.client.post(self.base+'recovery/review/',{'intent':page.context['recovery_intent']})

    def test_review_confirmation_and_history_keep_ticket_out_of_browser_and_session(self):
        response=self.start();self.assertEqual(response.status_code,302)
        self.remote.recovery_review.assert_called_once()
        page=self.client.get(response['Location'])
        self.assertContains(page,'核对完成');self.assertContains(page,'确认恢复原安装')
        self.assertNotContains(page,self.review['result']['token'])
        self.assertNotIn(self.review['result']['token'],str(dict(self.client.session)))
        confirm=recovery_row(self.op,kind='confirm');self.remote.recovery_confirm.return_value=confirm
        answer=self.client.post(response['Location']+'confirm/')
        self.assertEqual(answer.status_code,302)
        call=self.remote.recovery_confirm.call_args
        self.assertNotIn('token',call.kwargs);self.assertEqual(call.kwargs['operation_id'],self.op)
        self.remote.recovery_request.return_value=confirm
        self.remote.operation.return_value['status']='succeeded'
        page=self.client.get(answer['Location']);self.assertContains(page,'原安装已完成')
        self.assertNotContains(page,'确认恢复原安装');self.assertNotContains(page,'核对已过期')

    def test_foreign_actor_revocation_and_changed_target_rejected_before_control_calls(self):
        stranger=get_user_model().objects.create_user('stranger-'+uuid.uuid4().hex,is_staff=True,is_superuser=True)
        self.client.force_login(stranger)
        self.assertEqual(self.client.get(self.base).status_code,404)
        self.assertEqual(self.client.post(self.base+'recovery/review/').status_code,403)
        self.remote.recovery_capability.assert_not_called()
        self.client.force_login(self.actor)
        changed=copy.deepcopy(AGENTS);changed['local']['instance_id']='replacement'
        with override_settings(SITEOS_SERVICE_INSTALL_AGENTS=changed):
            self.assertEqual(self.client.post(self.base+'recovery/review/').status_code,400)
        get_user_model().objects.filter(pk=self.actor.pk).update(is_superuser=False)
        self.assertEqual(self.client.post(self.base+'recovery/review/').status_code,403)
        self.remote.recovery_review.assert_not_called()

    def test_csrf_unknown_fields_and_cross_browser_intent_fail_before_review(self):
        protected=Client(enforce_csrf_checks=True);protected.force_login(self.actor)
        self.assertEqual(protected.post(self.base+'recovery/review/').status_code,403)
        page=self.client.get(self.base);intent=page.context['recovery_intent']
        self.assertEqual(self.client.post(self.base+'recovery/review/',{'intent':intent,'epoch':'99'}).status_code,400)
        self.client.logout();self.client.force_login(self.actor)
        self.assertEqual(self.client.post(self.base+'recovery/review/',{'intent':intent}).status_code,400)
        self.remote.recovery_review.assert_not_called()

    def test_lost_submission_response_is_looked_up_by_original_key_without_get_enqueue(self):
        from pluginhost.service_install.client import InstallationUnavailable
        self.remote.recovery_review.side_effect=InstallationUnavailable('response lost')
        response=self.start();self.assertEqual(response.status_code,503)
        key=self.remote.recovery_review.call_args.args[0]
        self.remote.recovery_request_key.return_value=self.review
        page=self.client.get(self.base+'recovery/')
        self.assertEqual(page.status_code,302)
        self.assertEqual(self.remote.recovery_request_key.call_args.args[0],key)
        self.assertEqual(self.remote.recovery_review.call_count,1)
        self.assertNotIn('token',str(dict(self.client.session)))

    def test_expired_review_and_changed_generation_are_not_confirmable(self):
        response=self.start()
        self.review['result']['expires_at']=time.time()-1
        page=self.client.get(response['Location']);self.assertContains(page,'核对已过期')
        self.assertNotContains(page,'确认恢复原安装')
        self.review['result']['expires_at']=time.time()+60;self.review['result']['epoch']=0
        page=self.client.get(response['Location']);self.assertNotContains(page,'确认恢复原安装')

    def test_lost_confirm_without_agent_acceptance_retains_original_review_return_path(self):
        from pluginhost.service_install.client import InstallationUnavailable
        response=self.start()
        self.remote.recovery_confirm.side_effect=InstallationUnavailable('response lost')
        answer=self.client.post(response['Location']+'confirm/')
        self.assertEqual(answer.status_code,503)
        key=self.remote.recovery_confirm.call_args.args[0]
        self.remote.recovery_request_key.return_value=None
        page=self.client.get(self.base+'recovery/')
        self.assertContains(page,'返回原核对结果')
        self.assertEqual(self.remote.recovery_request_key.call_args.args[0],key)
        self.assertEqual(self.remote.recovery_confirm.call_count,1)
        self.assertNotIn(self.review['result']['token'],str(dict(self.client.session)))

    def test_legacy_agent_does_not_offer_recovery_and_completed_target_is_not_reinitialized(self):
        self.remote.recovery_capability.return_value={'supported':False,'reason':'agent_upgrade_required'}
        page=self.client.get(self.base);self.assertNotContains(page,'核对原安装')
        self.assertEqual(self.client.post(self.base+'recovery/review/',{'intent':'invalid'}).status_code,400)
        self.remote.recovery_review.assert_not_called()

    def test_active_installation_links_only_owners_original_record_without_fresh_password_form(self):
        self.remote.catalog.return_value['active_installation']={'id':self.op,'status':'needs_recovery','phase':'initialize',
            'epoch':1,'plan':{'instance_id':'owned-target','release_digest':'a'*64,'storage':{'program':'data'}}}
        response=self.client.get('/admin/system/plugins/services/local/')
        self.assertRedirects(response,self.base,fetch_redirect_response=False)
        self.remote.inventory.assert_not_called()
        other=get_user_model().objects.create_user('other-'+uuid.uuid4().hex,is_staff=True,is_superuser=True)
        self.client.force_login(other)
        page=self.client.get('/admin/system/plugins/services/local/')
        self.assertEqual(page.status_code,409);self.assertNotContains(page,'name="admin_password"',status_code=409)
