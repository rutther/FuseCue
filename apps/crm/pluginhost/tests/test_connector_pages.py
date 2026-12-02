"""Source content/route tests. Canonical console shell/browser is a later gate."""
from types import SimpleNamespace
from unittest.mock import patch
from django.shortcuts import render
from django.test import TransactionTestCase, modify_settings, override_settings
from django.urls import reverse
from pluginhost.tests.test_service_connections import ServiceConnectionFixture, KEYS


@modify_settings(INSTALLED_APPS={'append': 'siteos_conversation_connector.apps.ConversationConnectorConfig'})
@override_settings(ROOT_URLCONF='pluginhost.tests.connector_urls', MIDDLEWARE=[
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
])
@override_settings(SITEOS_SERVICE_CONNECTOR_KEYS=KEYS, SITEOS_SERVICE_CONNECTOR_ACTIVE_KEY='test',
                   DEBUG=True, SITEOS_PLUGIN_SYNTHETIC_SQLITE=True)
class ConnectorPageTests(ServiceConnectionFixture, TransactionTestCase):
    plugin_test_id = 'siteos.conversations.connector'

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        def content(request, *, context, template, values=None, **kwargs):
            # Retain the real shell's SDK identity guard even though this
            # source fixture does not load the full console template graph.
            self.assertIs(request.plugin_context, context)
            return render(request, template, values)
        self.enterContext(patch('pluginhost.rendering.render_page', side_effect=content))

    def url(self, name, **kwargs):
        return reverse('plugin_admin:siteos.conversations.connector:' + name,
                       kwargs={'site_id': self.site.pk, **kwargs})

    def test_manager_reads_no_remote_service_and_shows_no_secret(self):
        connection = self.create()
        with patch('siteos_conversation_connector.views.ConversationClient') as remote:
            response = self.client.get(self.url('connections'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Synthetic remote service')
        self.assertNotContains(response, 'synthetic-service-secret')
        remote.assert_not_called()
        self.assertIn('no-store', response['Cache-Control'])

    def test_inbox_requires_explicit_connection_even_when_only_one_exists(self):
        self.create()
        with patch('siteos_conversation_connector.views.ConversationClient') as remote:
            response = self.client.get(self.url('inbox'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '选择会话连接')
        remote.assert_not_called()

    def test_create_form_uses_fixed_callback_and_does_not_echo_secret_on_validation_failure(self):
        page = self.client.get(self.url('create'))
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page['Referrer-Policy'], 'same-origin')
        form = page.context['form']
        data = {'registration': form['registration'].value(), 'label': 'Synthetic connection',
                'origin': 'https://service.example.invalid', 'client_id': '',
                'client_secret': 'synthetic-private-do-not-echo', 'scopes': ['conversations.read']}
        result = self.client.post(self.url('create'), data)
        self.assertEqual(result.status_code, 400)
        self.assertEqual(result['Referrer-Policy'], 'same-origin')
        self.assertNotContains(result, data['client_secret'], status_code=400)
        self.assertContains(result, 'https://website.example.invalid', status_code=400)

    def test_authorization_is_a_post_and_callback_has_no_referrer(self):
        connection = self.create()
        url = self.url('connection', connection_id=connection.pk)
        self.assertEqual(self.client.get(url).status_code, 200)
        response = self.client.post(url, {'action': 'authorize'})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response['Location'].startswith('https://service.example.invalid/oauth/authorize/'))
        callback = self.client.get(self.url('callback', connection_id=connection.pk), {'state': 'bad'})
        self.assertEqual(callback['Referrer-Policy'], 'no-referrer')
        self.assertNotEqual(callback.status_code, 500)

    def test_unknown_command_preserves_draft_key_and_old_revision_without_claiming_not_submitted(self):
        from siteos_conversation_connector.client import RemoteError
        connection = self.create()
        with patch('siteos_conversation_connector.views.ConversationClient') as factory:
            factory.return_value.command.side_effect = RemoteError('操作结果未确认', uncertain=True)
            factory.return_value.threads.side_effect = RemoteError('服务暂不可读取')
            response = self.client.post(self.url('command', connection_id=connection.pk, conversation_id=12),
                {'action': 'note', 'body': '保留这条草稿', 'expected_revision': '4', 'idempotency_key': 'same-key'})
        self.assertEqual(response.status_code, 503)
        self.assertContains(response, '保留这条草稿', status_code=503)
        self.assertContains(response, 'same-key', status_code=503)
        self.assertContains(response, 'name="expected_revision" value="4"', status_code=503)
        self.assertNotContains(response, '内容未提交', status_code=503)

    def test_shared_queue_renders_real_dto_and_unknown_note_preserves_its_original_revision(self):
        from siteos_conversation_connector.client import RemoteError
        connection = self.create()
        raw = {'id': 12, 'revision': 5, 'display_name': 'Synthetic customer', 'external_contact_id': 'synthetic',
            'status': 'open', 'privacy_state': 'active', 'unread_count': 1, 'reply_due': False,
            'last_message_at': '2026-11-03T12:00:00Z', 'last_message_preview': 'Synthetic inquiry',
            'account': {'id': 4, 'name': 'Synthetic account', 'channel': 'fixture', 'display_identity': 'Owned fixture',
                        'inbox_id': 8, 'inbox_name': 'Support'}, 'owner': {'id': 9, 'name': 'Remote agent'},
            'actions': ['note', 'claim', 'read', 'open', 'closed']}
        paging = {'page': 1, 'page_size': 25, 'pages': 1, 'total': 1, 'start': 1, 'end': 1, 'next': None, 'previous': None}
        with patch('siteos_conversation_connector.views.ConversationClient') as factory:
            factory.return_value.threads.return_value = {'results': [raw], 'pagination': paging}
            factory.return_value.detail.return_value = raw
            factory.return_value.messages.return_value = {'results': [], 'pagination': {**paging, 'total': 0, 'start': 0, 'end': 0}}
            factory.return_value.command.side_effect = RemoteError('操作结果未确认', uncertain=True)
            response = self.client.post(self.url('command', connection_id=connection.pk, conversation_id=12),
                {'action': 'note', 'body': 'Keep this original draft', 'expected_revision': '4', 'idempotency_key': 'original-key'})
        self.assertEqual(response.status_code, 503)
        self.assertContains(response, 'Synthetic customer', status_code=503)
        self.assertContains(response, 'Keep this original draft', status_code=503)
        self.assertNotContains(response, '内容未提交', status_code=503)
        self.assertContains(response, 'name="expected_revision" value="4"', status_code=503)
