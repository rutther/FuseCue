from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.test import TestCase
from django.utils import timezone
from pluginhost.tests.database import SiteSchemaMixin
from sitecore.models import Site

from siteos_conversations import api
from siteos_conversations.models import (Inbox, InboxMember, Connection, ChannelAccount, AccountBinding,
                                        Conversation, Message, DeliveryAttempt, Event)


class CoreFixture:
    def setUp(self):
        self.at = timezone.now()
        self.site = Site.objects.create(code='conversations_unit_a', name='A')
        self.other_site = Site.objects.create(code='conversations_unit_b', name='B')
        self.agent = get_user_model().objects.create_user('conversation-agent', is_staff=True)
        self.other_agent = get_user_model().objects.create_user('conversation-other', is_staff=True)
        self.inbox = Inbox.objects.create(site=self.site, name='客户沟通')
        InboxMember.objects.create(inbox=self.inbox, user=self.agent, role='agent')
        self.connection = Connection.objects.create(site=self.site, label='isolated', provider='isolated', enabled=True)
        self.account = ChannelAccount.objects.create(inbox=self.inbox, name='业务账号A', channel='isolated', state='ready', receive_enabled=True)
        self.binding = AccountBinding.objects.create(account=self.account, connection=self.connection, sequence=1, provider_scope='account-a')
        self.account.active_binding = self.binding
        self.account.save(update_fields=['active_binding'])
        self.context = SimpleNamespace(site=self.site, actor=self.agent,
                    permissions=frozenset(['conversations.read', 'conversations.reply', 'conversations.assign']))

    def incoming(self, event_id='event-1', **options):
        return api.ingest_message(site_id=self.site.pk, account_id=self.account.pk, binding_id=self.binding.pk,
                                  external_event_id=event_id, external_contact_id='customer-1', display_name='Alex',
                                  body='Please tell me more', occurred_at=self.at, **options)


class CoreTests(CoreFixture, SiteSchemaMixin, TestCase):
    def test_real_inbound_is_idempotent_and_has_no_required_sales_record(self):
        message = self.incoming()
        replay = self.incoming()
        self.assertEqual(message.pk, replay.pk)
        thread = message.conversation
        self.assertEqual((thread.unread_count, thread.reply_due), (1, True))
        self.assertEqual(Event.objects.filter(event_type='message.received').count(), 1)
        self.assertFalse(hasattr(thread, 'submission_id'))
        self.assertEqual(Message.objects.count(), 1)

    def test_same_contact_in_distinct_accounts_never_merges_threads(self):
        first = self.incoming()
        other = ChannelAccount.objects.create(inbox=self.inbox, name='B', channel='isolated', state='ready', receive_enabled=True)
        binding = AccountBinding.objects.create(account=other, connection=self.connection, sequence=1, provider_scope='account-b')
        other.active_binding = binding
        other.save(update_fields=['active_binding'])
        second = api.ingest_message(site_id=self.site.pk, account_id=other.pk, binding_id=binding.pk,
                                    external_event_id='event-1', external_contact_id='customer-1', display_name='Alex',
                                    body='Hello', occurred_at=timezone.now())
        self.assertNotEqual(first.conversation_id, second.conversation_id)

    def test_history_never_creates_a_reply_task_or_unread_event(self):
        message = self.incoming(history=True)
        thread = message.conversation
        self.assertEqual((thread.unread_count, thread.reply_due, thread.last_inbound_at), (0, False, None))
        self.assertFalse(Event.objects.filter(event_type='message.received').exists())

    def test_private_note_is_not_an_outbound_message_and_stale_revisions_are_rejected(self):
        thread = self.incoming().conversation
        note = api.add_note(self.context, thread.pk, body='Internal only', expected_revision=thread.revision, idempotency_key='note-one')
        replay = api.add_note(self.context, thread.pk, body='Internal only', expected_revision=thread.revision, idempotency_key='note-one')
        self.assertEqual(note.pk, replay.pk)
        self.assertEqual((note.direction, note.state), ('internal', 'note'))
        self.assertFalse(DeliveryAttempt.objects.exists())
        with self.assertRaises(api.CommandConflict):
            api.add_note(self.context, thread.pk, body='Stale', expected_revision=thread.revision, idempotency_key='note-two')

    def test_other_site_or_non_member_cannot_read_or_edit_thread(self):
        thread = self.incoming().conversation
        for context in [SimpleNamespace(site=self.other_site, actor=self.agent, permissions=self.context.permissions),
                        SimpleNamespace(site=self.site, actor=self.other_agent, permissions=self.context.permissions)]:
            with self.subTest(context=context), self.assertRaises(PermissionDenied):
                api.add_note(context, thread.pk, body='denied', expected_revision=thread.revision, idempotency_key='denied')
        self.assertEqual(Message.objects.count(), 1)

    def test_claim_close_and_mark_read_have_distinct_results(self):
        thread = self.incoming().conversation
        thread = api.claim(self.context, thread.pk, expected_revision=thread.revision, idempotency_key='claim')
        self.assertEqual(thread.owner_id, self.agent.pk)
        thread = api.mark_read(self.context, thread.pk, expected_revision=thread.revision, idempotency_key='read')
        self.assertEqual((thread.unread_count, thread.reply_due), (0, True))
        thread = api.set_status(self.context, thread.pk, status='closed', expected_revision=thread.revision, idempotency_key='close')
        self.assertEqual(thread.status, 'closed')
        self.assertEqual(Message.objects.count(), 1)

    def test_revoked_actor_and_read_only_member_cannot_write(self):
        thread = self.incoming().conversation
        InboxMember.objects.filter(user=self.agent).update(role='viewer')
        with self.assertRaises(PermissionDenied):
            api.add_note(self.context, thread.pk, body='denied', expected_revision=thread.revision, idempotency_key='viewer')
        InboxMember.objects.filter(user=self.agent).update(role='agent')
        get_user_model().objects.filter(pk=self.agent.pk).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            api.claim(self.context, thread.pk, expected_revision=thread.revision, idempotency_key='revoked')

    def test_same_command_key_cannot_change_payload(self):
        thread = self.incoming().conversation
        api.add_note(self.context, thread.pk, body='one', expected_revision=thread.revision, idempotency_key='same')
        with self.assertRaises(api.CommandConflict):
            api.add_note(self.context, thread.pk, body='two', expected_revision=thread.revision, idempotency_key='same')
        self.assertEqual(Message.objects.filter(direction='internal').count(), 1)

    def test_same_event_cannot_change_payload(self):
        self.incoming()
        self.at += timezone.timedelta(seconds=1)
        with self.assertRaises(api.CommandConflict):
            self.incoming()
        self.assertEqual(Message.objects.count(), 1)

    def test_late_history_does_not_overwrite_current_preview(self):
        current = self.incoming()
        self.at -= timezone.timedelta(days=2)
        self.incoming(event_id='old', history=True)
        current.conversation.refresh_from_db()
        self.assertEqual(current.conversation.last_message_at, current.occurred_at)
        self.assertEqual(current.conversation.unread_count, 1)

    def test_paused_or_wrong_binding_receivers_do_not_acknowledge_or_store_messages(self):
        self.account.receive_enabled = False
        self.account.save(update_fields=['receive_enabled'])
        with self.assertRaises(PermissionDenied):
            self.incoming()
        self.assertEqual(Message.objects.count(), 0)

    def test_privacy_restriction_prevents_late_ingest_or_note_restoration(self):
        thread = self.incoming().conversation
        Conversation.objects.filter(pk=thread.pk).update(privacy_state='erased', last_message_preview='')
        with self.assertRaises(PermissionDenied):
            self.incoming(event_id='late')
        with self.assertRaises(PermissionDenied):
            api.add_note(self.context, thread.pk, body='denied', expected_revision=thread.revision, idempotency_key='late-note')
        thread.refresh_from_db()
        self.assertEqual(thread.last_message_preview, '')
        self.assertEqual(Message.objects.count(), 1)
