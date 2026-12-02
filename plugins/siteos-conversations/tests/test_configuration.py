from types import SimpleNamespace

from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from pluginhost.tests.database import SiteSchemaMixin

from siteos_conversations import api, configuration
from siteos_conversations.models import AccountBinding, ChannelAccount, DeliveryAttempt, Inbox, InboxMember, Message
from test_core import CoreFixture


class ConfigurationTests(CoreFixture, SiteSchemaMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.context.permissions |= frozenset(['conversations.manage', 'conversations.admin'])

    def test_create_inbox_is_idempotent_and_creator_gets_an_explicit_manager_membership(self):
        inbox = configuration.create_inbox(self.context, name='Second inbox', idempotency_key='new-inbox')
        replay = configuration.create_inbox(self.context, name='Second inbox', idempotency_key='new-inbox')
        self.assertEqual(inbox.pk, replay.pk)
        self.assertEqual(InboxMember.objects.get(inbox=inbox, user=self.agent).role, 'manager')
        with self.assertRaises(api.CommandConflict):
            configuration.create_inbox(self.context, name='Different', idempotency_key='new-inbox')

    def test_new_business_account_is_a_draft_without_receiving_or_sending(self):
        account = configuration.create_account(self.context, inbox_id=self.inbox.pk, name='Second number',
                    channel='whatsapp', idempotency_key='new-account')
        self.assertEqual((account.state, account.send_enabled, account.receive_enabled), ('draft', False, False))
        self.assertIsNone(account.active_binding_id)
        replay = configuration.create_account(self.context, inbox_id=self.inbox.pk, name='Second number',
                    channel='whatsapp', idempotency_key='new-account')
        self.assertEqual(replay.pk, account.pk)

    def test_wrong_site_or_regular_agent_cannot_add_accounts(self):
        self.context.permissions -= frozenset(['conversations.admin'])
        for context in [self.context, SimpleNamespace(site=self.other_site, actor=self.agent, permissions=self.context.permissions)]:
            with self.subTest(context=context), self.assertRaises(PermissionDenied):
                configuration.create_account(context, inbox_id=self.inbox.pk, name='denied', channel='whatsapp', idempotency_key='denied')
        self.assertEqual(ChannelAccount.objects.count(), 1)

    def test_member_edit_uses_inbox_revision_and_does_not_change_deployment_permissions(self):
        member = configuration.set_member(self.context, inbox_id=self.inbox.pk, user_id=self.other_agent.pk,
                    role='viewer', enabled=True, expected_revision=0, idempotency_key='add-viewer')
        self.assertEqual(member.role, 'viewer')
        with self.assertRaises(api.CommandConflict):
            configuration.set_member(self.context, inbox_id=self.inbox.pk, user_id=self.other_agent.pk,
                    role='manager', enabled=True, expected_revision=0, idempotency_key='stale')
        self.assertFalse(self.other_agent.is_superuser)

    def test_binding_rotation_keeps_old_message_identity_and_pauses_the_new_binding(self):
        message = self.incoming()
        account = configuration.bind_account(self.context, account_id=self.account.pk, connection_id=self.connection.pk,
                    provider_scope=self.binding.provider_scope, configuration={}, display_identity='Updated channel label',
                    expected_revision=self.account.revision, idempotency_key='rotate')
        message.refresh_from_db()
        old = AccountBinding.objects.get(pk=self.binding.pk)
        self.assertEqual(message.binding_id, old.pk)
        self.assertIsNotNone(old.retired_at)
        self.assertNotEqual(account.active_binding_id, old.pk)
        self.assertEqual((account.state, account.send_enabled, account.receive_enabled), ('draft', False, False))

    def test_unresolved_delivery_blocks_binding_rotation_without_mutating_it(self):
        thread = self.incoming().conversation
        message = Message.objects.create(conversation=thread, binding=self.binding, direction='outbound',
                    state='unknown', body='Synthetic', occurred_at=self.at)
        DeliveryAttempt.objects.create(message=message, binding=self.binding, status='unknown')
        with self.assertRaises(ValidationError):
            configuration.bind_account(self.context, account_id=self.account.pk, connection_id=self.connection.pk,
                    provider_scope=self.binding.provider_scope, configuration={}, display_identity='new',
                    expected_revision=self.account.revision, idempotency_key='unknown')
        self.binding.refresh_from_db()
        self.assertIsNone(self.binding.retired_at)

    def test_account_with_message_history_rejects_a_different_number(self):
        message = self.incoming()
        with self.assertRaises(ValidationError):
            configuration.bind_account(self.context, account_id=self.account.pk, connection_id=self.connection.pk,
                    provider_scope='different-number', configuration={}, display_identity='Another number',
                    expected_revision=self.account.revision, idempotency_key='change-number')
        self.binding.refresh_from_db()
        self.account.refresh_from_db()
        message.refresh_from_db()
        self.assertIsNone(self.binding.retired_at)
        self.assertEqual(self.account.active_binding_id, self.binding.pk)
        self.assertEqual(message.binding_id, self.binding.pk)

    def test_connection_uses_a_secret_reference_and_cannot_smuggle_raw_secrets_in_binding_config(self):
        connection = configuration.create_connection(self.context, label='Managed credential', provider='meta',
                    credential_ref='env:SYNTHETIC_TOKEN', idempotency_key='connection')
        self.assertEqual(connection.credential_ref, 'env:SYNTHETIC_TOKEN')
        with self.assertRaises(ValidationError):
            configuration.bind_account(self.context, account_id=self.account.pk, connection_id=connection.pk,
                    provider_scope='test', configuration={'nested': {'access_token': 'not-a-reference'}},
                    display_identity='Synthetic', expected_revision=0, idempotency_key='secret')

    def test_replayed_configuration_rechecks_revoked_inbox_membership(self):
        self.context.permissions -= frozenset(['conversations.admin'])
        InboxMember.objects.filter(inbox=self.inbox, user=self.agent).update(role='manager')
        configuration.create_account(self.context, inbox_id=self.inbox.pk, name='Scoped', channel='whatsapp', idempotency_key='scoped')
        InboxMember.objects.filter(inbox=self.inbox, user=self.agent).update(enabled=False)
        with self.assertRaises(PermissionDenied):
            configuration.create_account(self.context, inbox_id=self.inbox.pk, name='Scoped', channel='whatsapp', idempotency_key='scoped')

    def test_inbox_manager_cannot_add_an_unrelated_global_staff_account(self):
        self.context.permissions -= frozenset(['conversations.admin'])
        InboxMember.objects.filter(inbox=self.inbox, user=self.agent).update(role='manager')
        with self.assertRaises(PermissionDenied):
            configuration.set_member(self.context, inbox_id=self.inbox.pk, user_id=self.other_agent.pk,
                    role='agent', enabled=True, expected_revision=0, idempotency_key='outsider')
