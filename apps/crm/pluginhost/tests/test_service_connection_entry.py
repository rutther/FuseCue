"""Settings entry must select an authorized site without installing anything."""
from unittest.mock import patch
from django.contrib.auth.models import Permission
from django.shortcuts import render
from django.test import TransactionTestCase, modify_settings, override_settings
from django.urls import reverse
from pluginhost.models import PluginOperation, PluginSiteState, ServiceInstallRequest
from pluginhost.tests.test_service_connections import ServiceConnectionFixture
from sitecore.models import Site


@modify_settings(INSTALLED_APPS={'append': 'siteos_conversation_connector.apps.ConversationConnectorConfig'})
@override_settings(ROOT_URLCONF='pluginhost.tests.connector_urls', MIDDLEWARE=[
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
])
class ServiceConnectionEntryTests(ServiceConnectionFixture, TransactionTestCase):
    plugin_test_id='siteos.conversations.connector'

    def setUp(self):
        super().setUp()
        permission=Permission.objects.get(codename='manage_deployment_plugins',content_type__app_label='pluginhost')
        self.user.user_permissions.add(permission)
        self.client.force_login(self.user)
        def content(request,template,values=None,*,status=200):
            return render(request,'pluginhost/service_install/'+template+'.html',values or {},status=status)
        self.enterContext(patch('pluginhost.service_install.views._render',side_effect=content))
        self.remote=self.enterContext(patch('pluginhost.service_install.views.ControlClient'))

    def test_explicit_authorized_site_choice_even_when_only_one_and_no_remote_or_mutation(self):
        before=(PluginOperation.objects.count(),ServiceInstallRequest.objects.count())
        response=self.client.get('/admin/system/plugins/services/connect/choose/')
        self.assertEqual(response.status_code,200)
        self.assertContains(response,'Host site')
        self.assertContains(response,reverse('plugin_admin:siteos.conversations.connector:create',kwargs={'site_id':self.site.pk}))
        self.assertContains(response,reverse('plugin_admin:siteos.conversations.connector:connections',kwargs={'site_id':self.site.pk}))
        self.assertEqual((PluginOperation.objects.count(),ServiceInstallRequest.objects.count()),before)
        self.remote.assert_not_called()

    def test_other_site_without_connection_permission_is_not_exposed_or_selected(self):
        other=Site.objects.create(code='hidden-'+self.uid,name='No access site',base_url='https://hidden.example.invalid')
        PluginSiteState.objects.create(site=other,installation=self.installation,enabled=True)
        response=self.client.get('/admin/system/plugins/services/connect/choose/')
        self.assertEqual(response.status_code,200)
        self.assertNotContains(response,'No access site')
        self.assertNotContains(response,'hidden.example.invalid')

    def test_unloaded_plugin_reports_actionable_state_without_importing_its_code(self):
        with override_settings(SITEOS_PLUGIN_SNAPSHOT=None):
            response=self.client.get('/admin/system/plugins/services/connect/choose/')
        self.assertEqual(response.status_code,200)
        self.assertContains(response,'尚未加载')
        self.assertNotContains(response,'connections/new/')
        self.remote.assert_not_called()

    def test_disabled_site_never_gets_a_direct_connect_action_and_get_does_not_enable(self):
        PluginSiteState.objects.filter(site=self.site,installation=self.installation).update(enabled=False)
        response=self.client.get('/admin/system/plugins/services/connect/choose/')
        self.assertEqual(response.status_code,200)
        self.assertContains(response,'没有可管理的已启用站点')
        self.assertNotContains(response,'connections/new/')
        self.assertFalse(PluginSiteState.objects.get(site=self.site,installation=self.installation).enabled)

    def test_revoked_deployment_manager_cannot_enumerate_sites_or_probe_agents(self):
        self.user.user_permissions.clear()
        response=self.client.get('/admin/system/plugins/services/connect/choose/')
        self.assertEqual(response.status_code,403)
        self.assertNotContains(response,'Host site',status_code=403)
        self.remote.assert_not_called()
