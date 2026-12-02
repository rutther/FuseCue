from datetime import timedelta

from django.core.exceptions import PermissionDenied
from django.test import TestCase
from django.utils import timezone

from siteos_conversations import api
from siteos_conversations.models import Conversation, Event, InboundReceipt, Message
from service_tests.test_workspace import WorkspaceFixture


class InboundIdentityTests(WorkspaceFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.account.refresh_from_db()
        self.payload = dict(site_id=self.workspace.pk, account_id=self.account.pk,
            binding_id=self.account.active_binding_id, external_event_id='shared-provider-message',
            external_contact_id='identity-contact', display_name='Identity contact',
            body='One provider message', occurred_at=timezone.now())

    def ingest(self, history=False, **changes):
        return api.ingest_message(**(self.payload | changes), history=history)

    def test_history_then_live_reuses_message_and_marks_live_once(self):
        historical = self.ingest(history=True)
        thread = historical.conversation
        self.assertEqual(thread.unread_count, 0)
        self.assertIsNone(thread.last_inbound_at)
        live = self.ingest()
        self.assertEqual(live.pk, historical.pk)
        self.assertEqual(self.ingest().pk, historical.pk)
        self.assertEqual(self.ingest(history=True).pk, historical.pk)
        thread.refresh_from_db()
        self.assertEqual(thread.unread_count, 1)
        self.assertTrue(thread.reply_due)
        self.assertEqual(thread.last_inbound_at, self.payload['occurred_at'])
        self.assertEqual(thread.messages.count(), 1)
        self.assertEqual(InboundReceipt.objects.filter(result_key=str(live.message_key)).count(), 2)
        self.assertEqual(Event.objects.filter(conversation=thread, event_type='message.received').count(), 1)

    def test_live_then_history_does_not_change_unread_revision_or_timeline(self):
        live = self.ingest()
        original = Conversation.objects.get(pk=live.conversation_id)
        imported = self.ingest(history=True)
        self.assertEqual(imported.pk, live.pk)
        self.assertEqual(self.ingest(history=True).pk, live.pk)
        current = Conversation.objects.get(pk=original.pk)
        self.assertEqual(current.revision, original.revision)
        self.assertEqual(current.unread_count, original.unread_count)
        self.assertEqual(current.messages.count(), 1)

    def test_cross_kind_payload_conflict_does_not_create_second_receipt(self):
        self.ingest(history=True)
        for changes in ({'body': 'different'}, {'external_contact_id': 'different-contact'},
                        {'occurred_at': self.payload['occurred_at'] + timedelta(seconds=1)}):
            with self.subTest(changes=changes), self.assertRaises(api.CommandConflict):
                self.ingest(**changes)
        self.assertEqual(InboundReceipt.objects.filter(external_event_id=self.payload['external_event_id']).count(), 1)

    def test_live_copy_cannot_reopen_privacy_restricted_history(self):
        historical = self.ingest(history=True)
        Conversation.objects.filter(pk=historical.conversation_id).update(privacy_state='restricted')
        for history in (True, False):
            with self.subTest(history=history), self.assertRaises(PermissionDenied):
                self.ingest(history=history)

    def test_same_kind_replay_still_rejects_changed_body(self):
        self.ingest()
        with self.assertRaises(api.CommandConflict):
            self.ingest(body='changed')

    def test_display_name_change_does_not_change_provider_message_identity(self):
        message = self.ingest(history=True)
        self.assertEqual(self.ingest(display_name='Updated profile').pk, message.pk)
        self.assertEqual(self.ingest(display_name='Another profile name').pk, message.pk)
        self.assertEqual(self.ingest(history=True, display_name='Historical profile').pk, message.pk)

    def test_account_with_history_cannot_be_reused_for_a_different_number(self):
        from siteos_conversations import configuration
        from django.core.exceptions import ValidationError
        self.account.refresh_from_db()
        original = self.account.active_binding
        with self.assertRaises(ValidationError):
            configuration.bind_account(self.context, account_id=self.account.pk,
                connection_id=original.connection_id, provider_scope='different-number',
                configuration={}, display_identity='Another number',
                expected_revision=self.account.revision, idempotency_key='new-number')
        self.account.refresh_from_db()
        self.assertEqual(self.account.active_binding_id, original.pk)

    def test_same_provider_identity_can_rotate_binding_credentials(self):
        from siteos_conversations import configuration
        self.account.refresh_from_db()
        original = self.account.active_binding
        configuration.bind_account(self.context, account_id=self.account.pk,
            connection_id=original.connection_id, provider_scope=original.provider_scope,
            configuration={}, display_identity='Same number',
            expected_revision=self.account.revision, idempotency_key='same-number-rotation')
        self.account.refresh_from_db()
        self.assertNotEqual(self.account.active_binding_id, original.pk)
        self.assertEqual(self.thread.messages.count(), 1)

    def test_same_external_id_is_not_global_across_bindings(self):
        from siteos_conversations import configuration
        from siteos_conversations.models import AccountBinding, ChannelAccount, Connection
        first = self.ingest()
        second = configuration.create_account(self.context, inbox_id=self.inbox.pk,
            name='Second number', channel='fixture', idempotency_key='second-number')
        link = Connection.objects.create(site=self.workspace, label='Second', provider='fixture', enabled=True)
        binding = AccountBinding.objects.create(account=second, connection=link, sequence=1, provider_scope='second')
        ChannelAccount.objects.filter(pk=second.pk).update(active_binding=binding, state='ready', receive_enabled=True)
        other = self.ingest(account_id=second.pk, binding_id=binding.pk)
        self.assertNotEqual(first.pk, other.pk)
        self.assertNotEqual(first.conversation_id, other.conversation_id)
