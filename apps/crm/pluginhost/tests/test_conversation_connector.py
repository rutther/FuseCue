"""Connector DTO/API boundaries; raw transport is stubbed here, not HTTP proof."""
import json
from types import SimpleNamespace
from unittest.mock import patch
import uuid
from django.test import SimpleTestCase
from pluginhost.service_connections.provider import Provider
from pluginhost.service_connections.transport import Endpoint, Response, ConnectionError


class ConversationConnectorClientTests(SimpleTestCase):
    def setUp(self):
        self.connection = SimpleNamespace(pk=uuid.uuid4(), revision=1, remote_workspace_id=7,
            remote_workspace_key=uuid.uuid4(), remote_instance_key=uuid.uuid4())
        self.context = SimpleNamespace(permissions=frozenset(['connections.use', 'conversations.read',
            'conversations.reply', 'conversations.assign', 'panels.read']))
        self.enterContext(patch('pluginhost.service_connections.flows.checked', return_value=(self.connection, self.context)))
        self.token = self.enterContext(patch('pluginhost.service_connections.flows.access_token', return_value='s' * 40))
        provider = Provider(Endpoint('https://service.example.invalid'), client_id='synthetic-client',
            client_secret='synthetic-secret', callback_uri='https://website.example.invalid/callback/')
        self.enterContext(patch('pluginhost.service_connections.flows.provider_for', return_value=provider))
        self.remote = self.enterContext(patch.object(provider.transport, 'request', side_effect=self.response))
        self.payload = {'results': [], 'pagination': {'page': 1, 'page_size': 25, 'pages': 1, 'total': 0,
                        'start': 0, 'end': 0, 'next': None, 'previous': None}}

    def response(self, method, path, **kwargs):
        if path == '/api/v1/identity/':
            data = {'instance_key': str(self.connection.remote_instance_key), 'api_version': '1'}
        else:
            data = self.payload
        return Response(200, {}, json.dumps(data).encode())

    def connector(self):
        from siteos_conversation_connector.client import ConversationClient
        return ConversationClient(self.context, self.connection.pk)

    def test_reply_accepts_only_explicit_queued_submission_contract(self):
        original = self.response
        accepted = {'id': 12, 'revision': 5,
            'result_message': {'id': 81, 'direction': 'outbound', 'state': 'queued'}}
        def response(method, path, **kwargs):
            if path.endswith('/send/'):
                return Response(202, {}, json.dumps(accepted).encode())
            return original(method, path, **kwargs)
        self.remote.side_effect = response
        result = self.connector().command(12, action='reply', revision=4, key='reply-one', body='Reply')
        self.assertEqual(result, accepted)
        self.assertEqual(json.loads(self.remote.call_args.kwargs['body']),
            {'expected_revision': 4, 'body': 'Reply'})
        self.assertEqual(self.token.call_args.kwargs['scope'], 'conversations.reply')

    def test_202_on_other_routes_or_without_message_is_not_success(self):
        from siteos_conversation_connector.client import RemoteError
        original = self.response
        def response(method, path, **kwargs):
            if method == 'POST':
                return Response(202, {}, b'{}')
            return original(method, path, **kwargs)
        self.remote.side_effect = response
        for action in ('reply', 'note'):
            with self.subTest(action=action), self.assertRaises(RemoteError) as raised:
                self.connector().command(12, action=action, revision=4, key='command-one', body='Text')
            self.assertTrue(raised.exception.uncertain)

    def test_queue_uses_fixed_workspace_api_and_never_reads_remote_database(self):
        result = self.connector().threads(query='支持 & support', scope='all', page=2)
        self.assertEqual(result, self.payload)
        calls = self.remote.call_args_list
        self.assertEqual(calls[0].args[:2], ('GET', '/api/v1/identity/'))
        self.assertTrue(calls[-1].args[1].startswith('/api/v1/workspaces/7/conversations/?'))
        self.assertIn('page=2', calls[-1].args[1])
        self.assertEqual(calls[-1].kwargs['headers']['Authorization'], 'Bearer ' + 's' * 40)

    def test_commands_whitelist_action_scope_payload_and_keep_idempotency_key(self):
        self.payload = {'id': 12, 'revision': 5}
        self.connector().command(12, action='note', revision=4, key='same-operation', body='Only internal')
        call = self.remote.call_args
        self.assertEqual(call.args[:2], ('POST', '/api/v1/workspaces/7/conversations/12/notes/'))
        self.assertEqual(call.kwargs['headers']['Idempotency-Key'], 'same-operation')
        self.assertEqual(json.loads(call.kwargs['body']), {'expected_revision': 4, 'body': 'Only internal'})
        self.assertEqual(self.token.call_args.kwargs['scope'], 'conversations.reply')
        from siteos_conversation_connector.client import RemoteError
        for action in ('delete', 'https://evil.example.invalid', '../send'):
            with self.assertRaises(RemoteError):
                self.connector().command(12, action=action, revision=4, key='same-operation')

    def test_lost_write_response_is_unknown_and_never_automatically_retried(self):
        from siteos_conversation_connector.client import RemoteError
        client = self.connector()
        def fail(method, path, **kwargs):
            if method == 'POST':
                raise ConnectionError('synthetic response lost')
            return self.response(method, path, **kwargs)
        self.remote.side_effect = fail
        with self.assertRaises(RemoteError) as caught:
            client.command(12, action='note', revision=4, key='preserved-key', body='Keep this draft')
        self.assertTrue(caught.exception.uncertain)
        self.assertEqual(sum(call.args[0] == 'POST' for call in self.remote.call_args_list), 1)

    def test_replaced_service_instance_is_rejected_before_any_conversation_read(self):
        from siteos_conversation_connector.client import RemoteError
        self.remote.return_value = Response(200, {}, json.dumps({'instance_key': str(uuid.uuid4()), 'api_version': '1'}).encode())
        self.remote.side_effect = None
        with self.assertRaises(RemoteError):
            self.connector().threads(query='', scope='open', page=1)
        self.assertEqual(self.remote.call_count, 1)

    def test_presenter_uses_dtos_and_dates_without_a_domain_model_import(self):
        from siteos_conversation_connector.presentation import thread
        value = thread({'id': 1, 'revision': 3, 'display_name': '合成 · Alexandria', 'external_contact_id': 'synthetic',
            'status': 'open', 'privacy_state': 'active', 'unread_count': 2, 'reply_due': False,
            'last_message_at': '2026-11-03T12:00:00Z', 'last_message_preview': 'Synthetic inquiry',
            'account': {'id': 4, 'name': 'Synthetic account', 'channel': 'fixture', 'display_identity': 'Owned fixture',
                        'inbox_id': 8, 'inbox_name': 'Support'}, 'owner': {'id': 9, 'name': 'Remote agent'}})
        self.assertEqual(value.pk, 1)
        self.assertEqual(value.account.inbox.name, 'Support')
        self.assertEqual(value.owner.get_username, 'Remote agent')
        self.assertEqual(value.last_message_at.year, 2026)
