"""Connector API/real-template contract; remote transport is synthetic here."""
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch
from pluginhost.tests.test_conversation_connector import ConversationConnectorClientTests
from pluginhost.tests.test_connector_pages import ConnectorPageTests


class HistoryClientTests(ConversationConnectorClientTests):
    def test_cursor_is_opaque_encoded_and_uses_the_same_fixed_api(self):
        cursor = 'signed:opaque-value_123'
        self.connector().messages(12, cursor=cursor)
        parsed = urlsplit(self.remote.call_args.args[1])
        self.assertEqual(parsed.path, '/api/v1/workspaces/7/conversations/12/messages/')
        self.assertEqual(parse_qs(parsed.query)['cursor'], [cursor])
        self.assertNotIn('page', parse_qs(parsed.query))


class HistoryPageTests(ConnectorPageTests):
    def fixture_payload(self):
        raw = {'id': 12, 'revision': 5, 'display_name': 'Synthetic customer', 'external_contact_id': 'synthetic',
            'status': 'open', 'privacy_state': 'active', 'unread_count': 1, 'reply_due': False,
            'last_message_at': '2026-11-03T12:00:00Z', 'last_message_preview': 'Synthetic inquiry',
            'account': {'id': 4, 'name': 'Synthetic account', 'channel': 'fixture', 'display_identity': 'Owned fixture',
                        'inbox_id': 8, 'inbox_name': 'Support'}, 'owner': None, 'actions': ['note']}
        paging = {'page': 1, 'page_size': 50, 'pages': 1, 'total': 1, 'start': 1, 'end': 1, 'next': None, 'previous': None}
        return raw, paging

    def test_history_cursor_is_forwarded_without_leaking_into_other_threads_or_refresh(self):
        connection = self.create()
        raw, paging = self.fixture_payload()
        with patch('siteos_conversation_connector.views.ConversationClient') as factory:
            remote = factory.return_value
            remote.threads.return_value = {'results': [raw], 'pagination': paging}
            remote.detail.return_value = raw
            remote.messages.return_value = {'results': [], 'pagination': {**paging, 'page': 2, 'pages': 3,
                'total': 130, 'start': 51, 'end': 100, 'next': 3, 'previous': 1,
                'next_cursor': 'signed:older', 'previous_cursor': 'signed:newer'}}
            response = self.client.get(self.url('inbox'), {'connection': connection.pk,
                'thread': 12, 'messages_cursor': 'signed:incoming'})
        self.assertEqual(response.status_code, 200)
        remote.messages.assert_called_once_with(12, cursor='signed:incoming')
        self.assertEqual(parse_qs(urlsplit(response.context['older_url']).query)['messages_cursor'], ['signed:older'])
        self.assertNotIn('messages_cursor', response.context['entries'][0]['url'])
        self.assertNotIn('messages_cursor', response.context['latest_url'])
        self.assertContains(response, '查看最新消息')

    def test_invalid_cursor_failure_retains_draft_and_retry_restarts_history(self):
        from siteos_conversation_connector.client import RemoteError
        connection = self.create()
        raw, paging = self.fixture_payload()
        with patch('siteos_conversation_connector.views.ConversationClient') as factory:
            remote = factory.return_value
            remote.command.side_effect = RemoteError('操作未确认', uncertain=True)
            remote.threads.return_value = {'results': [raw], 'pagination': paging}
            remote.detail.return_value = raw
            remote.messages.side_effect = RemoteError('历史位置无效', status=400)
            response = self.client.post(self.url('command', connection_id=connection.pk, conversation_id=12)
                + '?messages_cursor=stale', {'action': 'note', 'body': '保留草稿',
                    'expected_revision': '4', 'idempotency_key': 'same-history-operation'})
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, '保留草稿', status_code=400)
        self.assertNotIn('messages_cursor', response.context['retry_url'])
