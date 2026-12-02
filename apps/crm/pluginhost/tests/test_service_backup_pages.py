import copy
import uuid
from unittest.mock import patch
from django.conf import settings
from django.contrib.auth import get_user_model
from django.shortcuts import render
from django.test import Client,TransactionTestCase,override_settings
from pluginhost.service_install.client import InstallationUnavailable
from pluginhost.tests.test_service_install_client import AGENTS,CATALOG


@override_settings(SITEOS_SERVICE_INSTALL_AGENTS=AGENTS,SITEOS_PLUGIN_DEPLOYMENT_OPERATOR_GROUPS=())
class ServiceBackupPageTests(TransactionTestCase):
    def _fixture_teardown(self):self.assertTrue(settings.SITEOS_SERVICE_CONNECTOR_TEST)

    def setUp(self):
        self.actor=get_user_model().objects.create_user('backup-'+uuid.uuid4().hex,is_staff=True,is_superuser=True)
        self.client.force_login(self.actor)
        self.base='/admin/system/plugins/services/local/backups/'
        self.installation=str(uuid.uuid4());self.backup=str(uuid.uuid4());self.resume=str(uuid.uuid4())
        def content(request,template,values=None,*,status=200):
            return render(request,'pluginhost/service_install/'+template+'.html',values or {},status=status)
        self.enterContext(patch('pluginhost.service_install.views._render',side_effect=content))
        self.factory=self.enterContext(patch('pluginhost.service_install.backup_client.BackupClient'))
        self.remote=self.factory.return_value
        self.remote.catalog.return_value={**copy.deepcopy(CATALOG),
            'completed_installation':{'id':self.installation,'status':'succeeded'},
            'backup_control':{'protocol':1,'asynchronous':True}}
        self.remote.capability.return_value={'supported':True,'reason':''}
        self.remote.records.return_value={'records':[],'next_cursor':None,'active_backup_id':None}
        self.row={'id':self.backup,'installation_id':self.installation,'kind':'backup','status':'queued',
            'state':'queued','phase':'queued','epoch':0,'created_at':1700000000,'updated_at':1700000000,
            'service_operation_id':None,'origin_current_session':True}
        self.remote.backup_key.return_value=None
        self.remote.create.return_value=self.row
        self.remote.record.return_value=self.row
        self.remote.resume_key.return_value=None
        self.remote.resume.return_value={'id':self.resume,'backup_id':self.backup,'status':'queued','error_code':''}

    def test_history_is_read_only_and_finished_detail_has_real_receipt(self):
        page=self.client.get(self.base)
        self.assertContains(page,'备份与恢复')
        self.assertContains(page,'尚无备份记录')
        self.remote.create.assert_not_called();self.remote.resume.assert_not_called()
        self.remote.record.return_value={**self.row,'status':'succeeded','state':'succeeded','phase':'complete',
            'service_operation_id':str(uuid.uuid4())}
        page=self.client.get(self.base+self.backup+'/')
        self.assertContains(page,'备份完成')
        self.assertContains(page,self.remote.record.return_value['service_operation_id'])

    def test_capacity_failure_explains_recovery_without_showing_a_generic_unknown_result(self):
        self.remote.record.return_value={**self.row,'status':'needs_recovery','state':'needs_recovery','phase':'capacity_wait'}
        page=self.client.get(self.base+self.backup+'/')
        self.assertContains(page,'容量或存储检查未通过')
        self.assertContains(page,'共享预留')
        self.assertNotContains(page,'上次处理未取得确定结果')

    def test_pending_resume_does_not_repeat_stale_capacity_warning(self):
        self.remote.record.return_value={**self.row,'status':'needs_recovery','state':'needs_recovery','phase':'capacity_wait'}
        self.remote.resume_request.return_value={'id':self.resume,'backup_id':self.backup,'status':'queued'}
        page=self.client.get(self.base+self.backup+'/resume/'+self.resume+'/')
        self.assertContains(page,'核对已排队')
        self.assertNotContains(page,'容量或存储检查未通过')

    def test_create_uses_same_key_after_lost_response_and_never_recreates(self):
        intent=self.client.get(self.base).context['intent']
        self.remote.create.side_effect=InstallationUnavailable('private-secret-path')
        failed=self.client.post(self.base+'create/',{'intent':intent})
        self.assertEqual(failed.status_code,503)
        self.assertNotContains(failed,'private-secret-path',status_code=503)
        self.assertContains(failed,intent,status_code=503)
        self.remote.backup_key.return_value=self.row
        repeated=self.client.post(self.base+'create/',{'intent':failed.context['intent']})
        self.assertEqual(repeated.status_code,302)
        self.assertEqual(repeated['Location'],self.base+self.backup+'/')
        self.assertEqual(self.remote.create.call_count,1)

    def test_role_target_csrf_and_changed_session_reject_before_mutation(self):
        intent=self.client.get(self.base).context['intent']
        protected=Client(enforce_csrf_checks=True);protected.force_login(self.actor)
        self.assertEqual(protected.post(self.base+'create/',{'intent':intent}).status_code,403)
        self.client.logout();self.client.force_login(self.actor)
        self.assertEqual(self.client.post(self.base+'create/',{'intent':intent}).status_code,400)
        self.assertEqual(self.client.post(self.base+'create/',{'intent':intent,'unexpected':'x'}).status_code,400)
        self.remote.create.assert_not_called()
        self.factory.reset_mock()
        self.assertEqual(self.client.get(self.base.replace('local','unknown')).status_code,404)
        get_user_model().objects.filter(pk=self.actor.pk).update(is_superuser=False)
        self.assertEqual(self.client.get(self.base).status_code,403)
        self.factory.assert_not_called()

    def test_changed_installation_refuses_original_intent(self):
        intent=self.client.get(self.base).context['intent']
        self.remote.catalog.return_value['completed_installation']['id']=str(uuid.uuid4())
        self.assertEqual(self.client.post(self.base+'create/',{'intent':intent}).status_code,400)
        self.remote.create.assert_not_called();self.remote.backup_key.assert_not_called()

    def test_expired_intent_can_find_accepted_work_but_cannot_start_new_work(self):
        with patch('django.core.signing.time.time',return_value=1000):
            intent=self.client.get(self.base).context['intent']
        self.assertEqual(self.client.post(self.base+'create/',{'intent':intent}).status_code,400)
        self.remote.create.assert_not_called()
        self.remote.backup_key.return_value=self.row
        found=self.client.post(self.base+'create/',{'intent':intent})
        self.assertEqual(found.status_code,302)
        self.remote.create.assert_not_called()

    def test_deployment_admin_can_resume_history_only_with_explicit_confirmation(self):
        self.remote.record.return_value={**self.row,'status':'needs_recovery','state':'needs_recovery',
            'origin_current_session':False}
        page=self.client.get(self.base+self.backup+'/')
        self.assertContains(page,'核对并继续原任务')
        intent=page.context['intent']
        self.assertEqual(self.client.post(self.base+self.backup+'/resume/',{'intent':intent}).status_code,400)
        self.remote.resume.assert_not_called()
        result=self.client.post(self.base+self.backup+'/resume/',{'intent':intent,'confirmed':'yes'})
        self.assertEqual(result.status_code,302)
        self.assertIn(self.resume,result['Location'])
        self.remote.resume.assert_called_once()

    def test_unsupported_and_unavailable_are_not_fake_empty_history(self):
        self.remote.capability.return_value={'supported':False,'reason':'agent_upgrade_required'}
        page=self.client.get(self.base)
        self.assertContains(page,'当前版本尚未开放备份管理')
        self.remote.records.assert_not_called()
        self.remote.capability.side_effect=InstallationUnavailable('root-secret')
        page=self.client.get(self.base)
        self.assertEqual(page.status_code,503)
        self.assertNotContains(page,'尚无备份记录',status_code=503)
        self.assertNotContains(page,'root-secret',status_code=503)
