from django.contrib.auth import get_user_model
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from identity.access import context_for
from identity.models import Workspace, Membership
from siteos_conversations import api, configuration
from siteos_conversations.models import InboxMember, ChannelAccount, Connection, AccountBinding, Message


class WorkspaceFixture:
    def setUp(self):
        self.workspace = Workspace.objects.create(name='Independent support', slug='support')
        self.other = Workspace.objects.create(name='Other workspace', slug='other')
        self.user = get_user_model().objects.create_user('local-agent', password='Synthetic-only!Private-927', is_staff=True)
        self.member = Membership.objects.create(workspace=self.workspace, user=self.user, role='admin')
        self.context = context_for(self.user, self.workspace.pk)
        self.inbox = configuration.create_inbox(self.context, name='Support', idempotency_key='inbox')
        self.account = configuration.create_account(self.context, inbox_id=self.inbox.pk, name='Support account',
                                                   channel='fixture', idempotency_key='account')
        link = Connection.objects.create(site=self.workspace, label='Synthetic', provider='fixture', enabled=True)
        binding = AccountBinding.objects.create(account=self.account, connection=link, sequence=1, provider_scope='synthetic')
        ChannelAccount.objects.filter(pk=self.account.pk).update(active_binding=binding, state='ready', receive_enabled=True)
        self.thread = api.ingest_message(site_id=self.workspace.pk, account_id=self.account.pk, binding_id=binding.pk,
            external_event_id='new-message', external_contact_id='synthetic-customer', display_name='Synthetic customer',
            body='Independent workspace question', occurred_at=timezone.now()).conversation
        self.root = f'/app/workspaces/{self.workspace.pk}/'
        self.client.force_login(self.user)


class WorkspaceTests(WorkspaceFixture, TestCase):

    @override_settings(CONVERSATIONS_OUTBOUND_POLICIES={'whatsapp': 'siteos_whatsapp.policy.validate_text'})
    def test_reply_and_note_have_distinct_controls_and_reply_is_queued_once(self):
        ChannelAccount.objects.filter(pk=self.account.pk).update(channel='whatsapp', send_enabled=True)
        self.thread.external_contact_id = '15550000001'
        self.thread.save()
        page = self.client.get(self.root + 'inbox/')
        self.assertContains(page, '回复客户')
        self.assertContains(page, '内部备注')
        self.assertContains(page, 'value="reply"')
        payload = {'action': 'reply', 'body': 'Synthetic browser reply',
            'expected_revision': self.thread.revision, 'idempotency_key': 'browser-reply'}
        for _ in range(2):
            response = self.client.post(self.root + f'conversations/{self.thread.pk}/command/', payload)
            self.assertEqual(response.status_code, 302)
        self.assertEqual(Message.objects.filter(direction='outbound', state='queued').count(), 1)
        self.assertFalse(Message.objects.filter(direction='internal').exists())
        page = self.client.get(self.root + 'inbox/')
        self.assertContains(page, '等待发送')
        payload.update(body='Keep my unsent text', idempotency_key='new-stale-reply')
        response = self.client.post(self.root + f'conversations/{self.thread.pk}/command/', payload)
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, 'Keep my unsent text', status_code=409)

    def test_unconfigured_channel_cannot_reply_but_keeps_internal_notes(self):
        response = self.client.get(self.root + 'inbox/')
        self.assertNotContains(response, 'value="reply"')
        self.assertContains(response, 'value="note"')

    def test_own_workspace_routes_render_domain_pages_without_website_shell(self):
        for route in ('inbox/', 'accounts/', 'teams/', 'runtime/'):
            response = self.client.get(self.root + route)
            self.assertEqual(response.status_code, 200, route)
            self.assertIn('no-store', response['Cache-Control'])
            self.assertContains(response, 'Independent support')
        page = self.client.get(self.root + 'inbox/')
        self.assertContains(page, 'Independent workspace question')
        self.assertContains(page, '/assets/workspace.css')
        self.assertNotContains(page, '/admin/plugins/')
        self.assertEqual(self.client.get('/assets/workspace.css').status_code, 200)
        self.assertEqual(self.client.get('/assets/private.json').status_code, 404)

    def test_note_is_csrf_guarded_idempotent_and_conflict_preserves_input(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        url = self.root + f'conversations/{self.thread.pk}/command/?q=customer&scope=all'
        payload = {'action': 'note', 'body': 'Private handoff context', 'expected_revision': self.thread.revision,
                   'idempotency_key': 'browser-note'}
        self.assertEqual(client.post(url, payload).status_code, 403)
        client.get(self.root + 'inbox/')
        payload['csrfmiddlewaretoken'] = client.cookies[settings.CSRF_COOKIE_NAME].value
        for _ in range(2):
            result = client.post(url, payload)
            self.assertEqual(result.status_code, 302)
            self.assertIn('q=customer', result['Location'])
        self.assertEqual(Message.objects.filter(conversation=self.thread, direction='internal').count(), 1)
        self.assertFalse(Message.objects.filter(direction='outbound').exists())
        payload.update(body='Unsaved after another operator changed state', idempotency_key='stale-edit')
        result = client.post(url, payload)
        self.assertEqual(result.status_code, 409)
        self.assertContains(result, payload['body'], status_code=409)
        self.assertEqual(Message.objects.filter(conversation=self.thread, direction='internal').count(), 1)

    def test_cross_workspace_member_cannot_be_added_even_with_guessed_user_id(self):
        foreign = get_user_model().objects.create_user('foreign-only', is_staff=True)
        Membership.objects.create(workspace=self.other, user=foreign, role='agent')
        page = self.client.get(self.root + 'teams/')
        self.assertNotContains(page, 'foreign-only')
        with self.assertRaises(PermissionDenied):
            configuration.set_member(self.context, inbox_id=self.inbox.pk, user_id=foreign.pk,
                role='agent', enabled=True, expected_revision=self.inbox.revision, idempotency_key='cross-scope')
        self.assertFalse(InboxMember.objects.filter(inbox=self.inbox, user=foreign).exists())

    def test_membership_revoked_after_context_creation_cannot_execute_command(self):
        self.member.enabled = False
        self.member.save()
        with self.assertRaises(PermissionDenied):
            api.add_note(self.context, self.thread.pk, body='must not commit',
                         expected_revision=self.thread.revision, idempotency_key='revoked-context')
        self.assertEqual(self.client.get(self.root + 'inbox/').status_code, 403)
        self.assertFalse(Message.objects.filter(direction='internal').exists())

    def test_member_update_replay_rechecks_target_workspace_membership(self):
        target = get_user_model().objects.create_user('local-target', is_staff=True)
        member = Membership.objects.create(workspace=self.workspace, user=target, role='agent')
        arguments = {'inbox_id': self.inbox.pk, 'user_id': target.pk, 'role': 'agent', 'enabled': True,
                     'expected_revision': self.inbox.revision, 'idempotency_key': 'member-grant'}
        configuration.set_member(self.context, **arguments)
        member.enabled = False
        member.save()
        with self.assertRaises(PermissionDenied):
            configuration.set_member(self.context, **arguments)

    def test_viewer_is_read_only_and_cannot_access_other_workspaces(self):
        self.member.role = 'viewer'
        self.member.save()
        self.assertEqual(self.client.get(self.root + 'inbox/').status_code, 200)
        for route in ('teams/', 'accounts/', 'runtime/'):
            self.assertEqual(self.client.get(self.root + route).status_code, 403)
        self.assertEqual(self.client.get(f'/app/workspaces/{self.other.pk}/inbox/').status_code, 403)
        page = self.client.get(self.root + 'inbox/')
        self.assertNotContains(page, '保存内部备注')
        with self.assertRaises(PermissionDenied):
            api.mark_read(context_for(self.user, self.workspace.pk), self.thread.pk,
                          expected_revision=self.thread.revision, idempotency_key='viewer-read-mutation')
