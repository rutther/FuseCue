from types import ModuleType

from django.test import RequestFactory, TestCase, override_settings
from django.urls import include, path
from pluginhost.sdk_access import PluginContext
from pluginhost.tests.database import SiteSchemaMixin

from siteos_conversations import views
from siteos_conversations.apps import ConversationsConfig
from test_core import CoreFixture


def urls():
    module = ModuleType('conversation_unit_urls')
    from siteos_admin import urls as host_urls
    definition = ConversationsConfig('siteos_conversations', __import__('siteos_conversations')).get_plugin_definition()
    children = [path(route.path, route.view, name=route.name) for route in definition.routes if route.kind == 'admin']
    children.append(path('resources/<path:asset_path>', lambda request: None, name='_asset'))
    nested = [path('siteos.conversations/sites/<int:site_id>/', include((children, 'siteos.conversations'), namespace='siteos.conversations'))]
    module.urlpatterns = [path('admin/plugins/', include((nested, 'plugin_admin'), namespace='plugin_admin')), *host_urls.urlpatterns]
    return module


class WorkspaceTests(CoreFixture, SiteSchemaMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()
        self.context = PluginContext('siteos.conversations', self.site, self.agent, self.context.permissions)

    def test_inbox_uses_real_data_one_canonical_shell_and_signed_asset_urls(self):
        thread = self.incoming().conversation
        request = self.factory.get('/admin/plugins/siteos.conversations/sites/1/', {'thread': thread.pk})
        request.user = self.agent
        request.plugin_context = self.context
        with override_settings(ROOT_URLCONF=urls()):
            response = views.inbox(request, context=self.context)
        content = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertIn('Please tell me more', content)
        self.assertIn('业务账号A', content)
        self.assertIn('内部备注', content)
        self.assertEqual(content.count('id="nc-primary-sidebar"'), 1)
        self.assertIn('/resources/assets/workspace.css', content)
        self.assertIn('/resources/assets/workspace.js', content)
        self.assertNotIn('/static/admin/plugins/', content)

    def test_post_note_redirects_to_same_thread_and_never_creates_outbound(self):
        thread = self.incoming().conversation
        request = self.factory.post('/command/', {'action': 'note', 'body': 'staff context',
                    'expected_revision': thread.revision, 'idempotency_key': 'ui-note'})
        request.user = self.agent
        request.plugin_context = self.context
        with override_settings(ROOT_URLCONF=urls()):
            response = views.command(request, context=self.context, conversation_id=thread.pk)
        self.assertEqual(response.status_code, 302)
        self.assertIn('thread=' + str(thread.pk), response.url)
        thread.refresh_from_db()
        self.assertEqual(thread.messages.filter(direction='internal', body='staff context').count(), 1)
        self.assertEqual(thread.messages.filter(direction='outbound').count(), 0)

    def test_closed_thread_explicitly_shows_closed_instead_of_a_pending_reply_label(self):
        thread = self.incoming().conversation
        thread.status = 'closed'
        thread.save(update_fields=['status'])
        request = self.factory.get('/inbox/', {'thread': thread.pk, 'scope': 'all'})
        request.user = self.agent
        request.plugin_context = self.context
        with override_settings(ROOT_URLCONF=urls()):
            response = views.inbox(request, context=self.context)
        content = response.content.decode()
        self.assertIn('当前会话已关闭', content)
        self.assertNotIn('<span class="cv-due">待回复</span>', content)

    def test_teams_page_creates_an_inbox_through_the_real_configuration_command(self):
        from uuid import uuid4
        context = PluginContext('siteos.conversations', self.site, self.agent,
                                 self.context.permissions | {'conversations.manage', 'conversations.admin'})
        request = self.factory.post('/teams/', {'action': 'inbox_create', 'create-name': 'New team scope',
                                   'create-idempotency_key': uuid4().hex})
        request.user = self.agent
        request.plugin_context = context
        with override_settings(ROOT_URLCONF=urls()):
            response = views.teams(request, context=context)
        self.assertEqual(response.status_code, 302)
        from siteos_conversations.models import Inbox, InboxMember
        created = Inbox.objects.get(site=self.site, name='New team scope')
        self.assertTrue(InboxMember.objects.filter(inbox=created, user=self.agent, role='manager').exists())

    def test_unknown_team_action_is_a_form_error_instead_of_a_server_error(self):
        context = PluginContext('siteos.conversations', self.site, self.agent,
                                 self.context.permissions | {'conversations.manage', 'conversations.admin'})
        request = self.factory.post('/teams/', {'action': 'invalid-action'})
        request.user, request.plugin_context = self.agent, context
        with override_settings(ROOT_URLCONF=urls()):
            response = views.teams(request, context=context)
        self.assertEqual(response.status_code, 400)

    def test_site_admin_sees_configuration_events_without_a_required_thread(self):
        from siteos_conversations import configuration
        from siteos_conversations.models import Event
        context = PluginContext('siteos.conversations', self.site, self.agent,
                                 self.context.permissions | {'conversations.manage', 'conversations.admin'})
        configuration.create_inbox(context, name='Audited configuration', idempotency_key='runtime-inbox')
        own = Event.objects.get(site=self.site, event_type='inbox.created')
        foreign = Event.objects.create(site=self.other_site, event_type='inbox.created')
        request = self.factory.get('/runtime/')
        request.user, request.plugin_context = self.agent, context
        with override_settings(ROOT_URLCONF=urls()):
            response = views.runtime(request, context=context)
        self.assertContains(response, str(own.event_key))
        self.assertNotContains(response, str(foreign.event_key))
        self.assertContains(response, 'Audited configuration')
        self.assertNotContains(response, '#None')

    def test_scope_manager_only_sees_configuration_events_in_their_own_scope(self):
        from siteos_conversations.models import Event, Inbox, InboxMember
        InboxMember.objects.filter(inbox=self.inbox, user=self.agent).update(role='manager')
        other = Inbox.objects.create(site=self.site, name='Unrelated scope')
        own = Event.objects.create(site=self.site, event_type='inbox.member_changed', payload={'inbox_id':self.inbox.pk})
        unrelated = Event.objects.create(site=self.site, event_type='inbox.member_changed', payload={'inbox_id':other.pk})
        context = PluginContext('siteos.conversations', self.site, self.agent,
                                 self.context.permissions | {'conversations.manage'})
        request = self.factory.get('/runtime/')
        request.user, request.plugin_context = self.agent, context
        with override_settings(ROOT_URLCONF=urls()):
            response = views.runtime(request, context=context)
        self.assertContains(response, str(own.event_key))
        self.assertNotContains(response, str(unrelated.event_key))
