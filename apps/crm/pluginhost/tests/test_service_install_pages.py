import copy
import uuid
from unittest.mock import patch
from django.conf import settings
from django.contrib.auth import get_user_model
from django.shortcuts import render
from django.test import TransactionTestCase,override_settings
from pluginhost.models import ServiceInstallRequest
from pluginhost.tests.test_service_install_client import AGENTS,CATALOG
from pluginhost.tests.test_service_install_forms import SNAPSHOT


@override_settings(SITEOS_SERVICE_INSTALL_AGENTS=AGENTS,SITEOS_PLUGIN_DEPLOYMENT_OPERATOR_GROUPS=())
class ServiceInstallPageTests(TransactionTestCase):
    def _fixture_teardown(self):self.assertTrue(settings.SITEOS_SERVICE_CONNECTOR_TEST)

    def setUp(self):
        self.actor=get_user_model().objects.create_user('panel-'+uuid.uuid4().hex,is_staff=True,is_superuser=True)
        self.client.force_login(self.actor)
        def content(request,template,values=None,*,status=200):
            return render(request,'pluginhost/service_install/'+template+'.html',values or {},status=status)
        self.enterContext(patch('pluginhost.service_install.views._render',side_effect=content))
        self.remote=self.enterContext(patch('pluginhost.service_install.views.ControlClient')).return_value
        self.remote.catalog.return_value=copy.deepcopy(CATALOG)
        self.remote.inventory.return_value=[copy.deepcopy(SNAPSHOT)]

    def _completed_for_maintenance(self):
        identity=str(uuid.uuid4())
        self.remote.catalog.return_value['completed_installation']={'id':identity,'status':'succeeded',
            'plan':{'release_digest':'a'*64,'instance_id':'owned-target',
                    'storage':{'program':'data','database':'data','media':'data','backup':'data'}},
            'application_origin':{'id':str(uuid.uuid4()),'installation_id':identity,'epoch':1,'status':'verified',
                                  'head_fingerprint':'b'*64,'error_code':''}}
        self.enterContext(patch('pluginhost.service_install.upgrades.entry_url',return_value='/admin/system/plugins/services/local/applications/owned-target/upgrades/'))
        return identity

    def test_installed_service_surfaces_current_publication_separate_from_original(self):
        from unittest.mock import Mock
        from pluginhost.models import ServiceMaintenanceSession
        sessions_before = set(ServiceMaintenanceSession.objects.values_list('pk', flat=True))
        identity=self._completed_for_maintenance()
        peer=Mock();peer.catalog.return_value={'current_version':'0.1.42','current_release':'c'*64,'maintenance_pending':False}
        binding={'actor_digest':'d'*64,'session_digest':'e'*64}
        with patch('pluginhost.service_install.upgrades._peer',return_value=(None,identity,binding,peer)):
            page=self.client.get('/admin/system/plugins/services/local/')
        self.assertEqual(page.status_code,200)
        self.assertContains(page,'当前发布版本')
        self.assertContains(page,'0.1.42')
        self.assertContains(page,'原安装记录')
        self.assertContains(page,'0.1.14')
        self.assertContains(page,'无待完成维护')
        self.assertNotContains(page,'name="admin_password"')
        peer.catalog.assert_called_once_with(**binding)
        self.assertSetEqual(set(ServiceMaintenanceSession.objects.values_list('pk', flat=True)), sessions_before)
        self.remote.queue.assert_not_called()

    def test_unavailable_current_metadata_does_not_claim_install_version_is_current(self):
        from pluginhost.service_install.client import InstallationUnavailable
        self._completed_for_maintenance()
        with patch('pluginhost.service_install.upgrades._peer',side_effect=InstallationUnavailable('private-canary')):
            page=self.client.get('/admin/system/plugins/services/local/')
        self.assertEqual(page.status_code,200)
        self.assertContains(page,'当前发布版本暂未核对')
        self.assertContains(page,'原安装记录')
        self.assertNotContains(page,'private-canary')
        self.assertNotContains(page,'name="admin_password"')

    def test_completed_target_has_manage_entry_and_never_issues_install_approval(self):
        from unittest.mock import Mock
        identity=self._completed_for_maintenance()
        peer=Mock();peer.catalog.return_value={'current_version':'0.1.42','current_release':'c'*64,'maintenance_pending':True}
        page=self.client.get('/admin/system/plugins/services/')
        self.assertContains(page,'管理已安装服务')
        with patch('pluginhost.service_install.upgrades._peer',return_value=(None,identity,{},peer)), \
                patch('pluginhost.service_install.approval.issue') as issue:
            page=self.client.get('/admin/system/plugins/services/local/')
        self.assertContains(page,'维护待完成')
        issue.assert_not_called()

    def test_target_metadata_is_real_and_initialization_fields_render(self):
        response=self.client.get('/admin/system/plugins/services/local/')
        self.assertEqual(response.status_code,200)
        self.assertContains(response,'owned-target')
        self.assertContains(response,'/owned/data')
        self.assertContains(response,'name="admin_password"')
        self.remote.inventory.assert_called_once()

    def test_no_agent_configuration_does_not_fabricate_an_online_server(self):
        with override_settings(SITEOS_SERVICE_INSTALL_AGENTS={}):response=self.client.get('/admin/system/plugins/services/')
        self.assertEqual(response.status_code,200)
        self.assertContains(response,'尚未配置安装代理')
        self.remote.catalog.assert_not_called()

    def test_installed_target_retains_read_only_version_storage_and_capacity(self):
        self.remote.catalog.return_value['completed_installation']={'id':str(uuid.uuid4()),'status':'succeeded',
            'plan':{'release_digest':'a'*64,'instance_id':'owned-target',
                    'storage':{'program':'data','database':'data','media':'data','backup':'data'}}}
        page=self.client.get('/admin/system/plugins/services/local/')
        self.assertContains(page,'此实例已经完成安装')
        self.assertContains(page,'0.1.14')
        self.assertContains(page,'/owned/data')
        self.assertContains(page,'目标服务器存储')
        self.assertContains(page,'/admin/system/plugins/services/local/backups/')
        self.assertNotContains(page,'name="admin_password"')
        repeated=self.client.post('/admin/system/plugins/services/local/',{'admin_password':'Do-not-reinitialize-1!'})
        self.assertEqual(repeated.status_code,400) # No valid actor/browser approval.
        self.remote.queue.assert_not_called()

    def test_revoked_operator_and_unconfigured_target_cannot_probe_agent(self):
        self.assertEqual(self.client.get('/admin/system/plugins/services/not-configured/').status_code,404)
        get_user_model().objects.filter(pk=self.actor.pk).update(is_superuser=False)
        self.assertEqual(self.client.get('/admin/system/plugins/services/local/').status_code,403)
        self.remote.catalog.assert_not_called()

    def test_installed_target_shows_origin_review_without_offering_reinstallation(self):
        identity=str(uuid.uuid4())
        installed={'id':identity,'status':'succeeded','plan':{'release_digest':'a'*64,
            'instance_id':'owned-target','storage':{'program':'data','database':'data','media':'data','backup':'data'}}}
        self.remote.catalog.return_value['completed_installation']=installed
        for status,text in (('verified','版本来源已核验'),('running','正在核验版本来源'),
                ('needs_review','版本来源需要核对')):
            installed['application_origin']={'id':str(uuid.uuid4()),'installation_id':identity,'epoch':1,
                'status':status,'head_fingerprint':'b'*64 if status=='verified' else None,
                'error_code':'origin_verification_required' if status=='needs_review' else ''}
            with self.subTest(status=status):
                page=self.client.get('/admin/system/plugins/services/local/')
                self.assertContains(page,text)
                self.assertNotContains(page,'name="admin_password"')
        self.remote.queue.assert_not_called()

    def test_cross_browser_approval_rejected_before_remote_queue_and_password_not_echoed(self):
        response=self.client.get('/admin/system/plugins/services/local/')
        proof=response.context['approval']
        self.client.logout();self.client.force_login(self.actor)
        values={'approval':proof,'admin_password':'Never-echo-this-fixture-1!'}
        response=self.client.post('/admin/system/plugins/services/local/',values)
        self.assertEqual(response.status_code,400)
        self.assertNotContains(response,values['admin_password'],status_code=400)
        self.assertFalse(ServiceInstallRequest.objects.filter(actor=self.actor).exists())

    def test_actual_form_post_repeats_same_request_without_a_second_queue(self):
        page=self.client.get('/admin/system/plugins/services/local/')
        values={'approval':page.context['approval'],'release_digest':'a'*64,'database_connection':'pg',
            'program_target':'data','database_target':'data','media_target':'data','temporary_target':'data','backup_target':'data',
            'admin_username':'owned-admin','admin_password':'Owned-page-fixture-password-1!',
            'workspace_name':'Owned support','workspace_slug':'owned-support','confirm':'on'}
        self.remote.request.return_value=None
        def queued(key,plan,initialization):
            row={'id':str(uuid.uuid4()),'status':'queued','phase':'queued','epoch':0,'updated_at':0,'error_code':None,'plan':plan}
            self.remote.operation.return_value=row
            return row
        self.remote.queue.side_effect=queued
        with patch('pluginhost.service_install.requests.ControlClient',return_value=self.remote):
            response=self.client.post('/admin/system/plugins/services/local/',values)
            self.assertEqual(response.status_code,302)
            repeated=self.client.post('/admin/system/plugins/services/local/',values)
            self.assertEqual(repeated['Location'],response['Location'])
            result=self.client.get(response['Location'])
        self.assertContains(result,'代理已受理')
        self.assertNotContains(result,values['admin_password'])
        self.assertEqual(self.remote.queue.call_count,1)
        self.assertEqual(ServiceInstallRequest.objects.filter(actor=self.actor).count(),1)

    def test_sensitive_install_post_requires_csrf_before_remote_calls(self):
        from django.test import Client
        protected=Client(enforce_csrf_checks=True);protected.force_login(self.actor)
        response=protected.post('/admin/system/plugins/services/local/',{'admin_password':'Owned-secret-not-submitted'})
        self.assertEqual(response.status_code,403)
        self.remote.catalog.assert_not_called()
        self.remote.queue.assert_not_called()

    def test_capacity_failure_readback_explains_preserved_task_and_does_not_requeue(self):
        from pluginhost.service_install.requests import prepare
        plan={'instance_id':'owned-target','release_digest':'a'*64}
        record=prepare(self.actor,identity=uuid.uuid4(),target_key='local',plan=plan)
        remote_id=str(uuid.uuid4())
        ServiceInstallRequest.objects.filter(pk=record.pk).update(state='accepted',remote_id=remote_id)
        self.remote.operation.return_value={'id':remote_id,'status':'needs_recovery','phase':'preflight',
            'epoch':1,'updated_at':0,'error_code':'capacity_check_failed','plan':plan}
        with patch('pluginhost.service_install.requests.ControlClient',return_value=self.remote), \
             patch('pluginhost.service_install.recovery.context',return_value={}):
            response=self.client.get('/admin/system/plugins/services/requests/'+str(record.pk)+'/')
        self.assertContains(response,'容量或存储检查未通过')
        self.assertContains(response,'原任务与数据已保留')
        self.remote.queue.assert_not_called()
