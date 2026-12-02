import json
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from identity.models import Membership
from siteos_conversations.models import Message, Conversation, InboxMember, Event
from service_tests.test_workspace import WorkspaceFixture


class RestTests(WorkspaceFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.api = f'/api/v1/workspaces/{self.workspace.pk}/'

    def post(self, path, payload, key='api-command', client=None):
        return (client or self.client).post(self.api + path, json.dumps(payload), content_type='application/json',
                                          HTTP_IDEMPOTENCY_KEY=key)

    def test_detail_reports_current_action_permissions_instead_of_making_client_guess(self):
        url = self.api + f'conversations/{self.thread.pk}/'
        self.assertIn('note', self.client.get(url).json()['actions'])
        self.member.role = 'viewer'
        self.member.save()
        self.assertEqual(self.client.get(url).json()['actions'], [])

    def test_session_required_and_user_impersonation_header_has_no_effect(self):
        client = Client()
        result = client.get(self.api + 'conversations/', HTTP_X_USER_ID=str(self.user.pk))
        self.assertEqual(result.status_code, 401)
        self.assertEqual(result.json()['error']['code'], 'authentication_required')
        self.assertEqual(self.client.get(f'/api/v1/workspaces/{self.other.pk}/conversations/').status_code, 403)
        workspaces = self.client.get('/api/v1/workspaces/').json()['results']
        self.assertEqual([row['id'] for row in workspaces], [self.workspace.pk])

    def test_paginated_conversations_and_messages_do_not_expose_credentials_or_raw_metadata(self):
        self.thread.metadata = {'access_token': 'must-never-be-returned'}
        self.thread.save()
        listing = self.client.get(self.api + 'conversations/?status=all&page_size=1').json()
        self.assertEqual(listing['pagination']['total'], 1)
        self.assertEqual(listing['results'][0]['id'], self.thread.pk)
        self.assertNotIn('must-never-be-returned', json.dumps(listing))
        detail = self.client.get(self.api + f'conversations/{self.thread.pk}/').json()
        self.assertEqual(detail['account']['inbox_id'], self.inbox.pk)
        messages = self.client.get(self.api + f'conversations/{self.thread.pk}/messages/').json()['results']
        self.assertEqual(messages[0]['body'], 'Independent workspace question')
        self.assertNotIn('identity_snapshot', messages[0])
        for query in ('page_size=501', 'page=-1', 'status=invalid'):
            self.assertEqual(self.client.get(self.api + 'conversations/?' + query).status_code, 400)

    def test_note_command_replay_and_stale_revision_match_domain_contract(self):
        path = f'conversations/{self.thread.pk}/notes/'
        payload = {'body': 'Only internal', 'expected_revision': self.thread.revision}
        for _ in range(2):
            response = self.post(path, payload)
            self.assertEqual(response.status_code, 200)
        self.assertEqual(Message.objects.filter(direction='internal').count(), 1)
        self.assertFalse(Message.objects.filter(direction='outbound').exists())
        conflict = self.post(path, {**payload, 'body': 'stale'}, key='other-command')
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()['error']['code'], 'version_conflict')
        self.assertEqual(conflict.json()['error']['current_revision'], self.thread.revision + 1)

    def test_csrf_and_json_shape_validation_cannot_be_bypassed(self):
        path = f'conversations/{self.thread.pk}/notes/'
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        response = self.post(path, {'body': 'forbidden', 'expected_revision': self.thread.revision}, client=client)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()['error']['code'], 'csrf_failed')
        for body in ('[]', '{"body":"a","body":"b","expected_revision":1}', '{broken'):
            self.assertEqual(self.client.post(self.api + path, body, content_type='application/json',
                                             HTTP_IDEMPOTENCY_KEY='invalid-json').status_code, 400)
        self.assertEqual(self.post(path, {'body': 'note', 'expected_revision': True}).status_code, 400)
        self.assertEqual(self.post(path, {'body': 'note', 'expected_revision': self.thread.revision, 'unknown': 1}).status_code, 400)
        self.assertFalse(Message.objects.filter(direction='internal').exists())

    def test_status_claim_read_and_inbox_creation_use_versioned_commands(self):
        for action, payload in [('claim', {}), ('read', {}), ('status', {'status': 'closed'})]:
            self.thread.refresh_from_db()
            response = self.post(f'conversations/{self.thread.pk}/{action}/',
                {'expected_revision': self.thread.revision, **payload}, key='command-' + action)
            self.assertEqual(response.status_code, 200)
        self.thread.refresh_from_db()
        self.assertEqual(self.thread.owner_id, self.user.pk)
        self.assertEqual(self.thread.status, 'closed')
        created = self.post('inboxes/', {'name': 'New team'}, key='new-inbox')
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.json()['name'], 'New team')

    def test_viewer_erasure_and_inbox_scope_apply_to_list_detail_and_commands(self):
        self.member.role = 'viewer'
        self.member.save()
        self.assertEqual(self.client.get(self.api + 'conversations/').status_code, 200)
        self.assertEqual(self.post(f'conversations/{self.thread.pk}/read/',
            {'expected_revision': self.thread.revision}).status_code, 403)
        self.assertEqual(self.client.get(self.api + 'accounts/').status_code, 403)
        InboxMember.objects.filter(inbox=self.inbox, user=self.user).delete()
        self.assertEqual(self.client.get(self.api + 'conversations/').json()['pagination']['total'], 0)
        self.assertEqual(self.client.get(self.api + f'conversations/{self.thread.pk}/').status_code, 404)
        self.member.role = 'admin'
        self.member.save()
        Conversation.objects.filter(pk=self.thread.pk).update(privacy_state='erased')
        self.assertEqual(self.client.get(self.api + f'conversations/{self.thread.pk}/messages/').status_code, 404)

    def test_openapi_is_real_and_scoped_event_results_omit_arbitrary_payloads(self):
        schema = self.client.get('/api/v1/openapi.json').json()
        self.assertEqual(schema['openapi'], '3.1.0')
        self.assertIn('/api/v1/workspaces/{workspace_id}/conversations/{conversation_id}/notes/', schema['paths'])
        Event.objects.create(site=self.workspace, event_type='test-only',
            payload={'access_token': 'private-must-not-return', 'body': 'private-message', 'inbox_id': self.inbox.pk})
        events = self.client.get(self.api + 'events/?after=0').json()
        self.assertTrue(events['results'])
        self.assertNotIn('private-must-not-return', json.dumps(events))
        self.assertNotIn('private-message', json.dumps(events))
        self.assertEqual(self.client.get(self.api + 'events/?after=-1').status_code, 400)
