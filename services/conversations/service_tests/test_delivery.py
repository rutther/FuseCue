from types import SimpleNamespace
from datetime import timedelta
from unittest.mock import Mock
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from siteos_conversations import outbound
from siteos_conversations.models import ChannelAccount, DeliveryAttempt, Message
from service_tests.test_workspace import WorkspaceFixture


@override_settings(CONVERSATIONS_OUTBOUND_POLICIES={'whatsapp': 'siteos_whatsapp.policy.validate_text'})
class DeliveryTests(WorkspaceFixture, TransactionTestCase):
    def setUp(self):
        super().setUp()
        ChannelAccount.objects.filter(pk=self.account.pk).update(channel='whatsapp', send_enabled=True)
        self.thread.external_contact_id = '15550000001'
        self.thread.save(update_fields=['external_contact_id'])
        self.message = outbound.queue_text(self.context, self.thread.pk, body='Synthetic delivery',
            expected_revision=self.thread.revision, idempotency_key='delivery-one')
        self.attempt = DeliveryAttempt.objects.get(message=self.message)

    def test_claim_is_durable_before_transport_and_success_is_not_resent(self):
        from siteos_conversations.delivery import deliver_one
        def send(binding, payload, key):
            # The committed claim survives even if the later delivery transaction rolls back.
            self.assertEqual(DeliveryAttempt.objects.get(pk=self.attempt.pk).status, 'claimed')
            self.assertEqual(payload['to'], '15550000001')
            return SimpleNamespace(external_message_id='wamid.synthetic-one')
        transport = Mock(side_effect=send)
        self.assertEqual(deliver_one(self.workspace.pk, self.attempt.pk, transport), 'accepted')
        self.assertEqual(deliver_one(self.workspace.pk, self.attempt.pk, transport), 'accepted')
        self.assertEqual(transport.call_count, 1)
        self.message.refresh_from_db()
        self.assertEqual(self.message.state, 'sent')

    def test_ambiguous_failure_is_unknown_and_not_automatically_retried(self):
        from siteos_conversations.delivery import deliver_one
        transport = Mock(side_effect=TimeoutError('never persist exception secrets'))
        self.assertEqual(deliver_one(self.workspace.pk, self.attempt.pk, transport), 'unknown')
        self.assertEqual(deliver_one(self.workspace.pk, self.attempt.pk, transport), 'unknown')
        self.assertEqual(transport.call_count, 1)
        self.attempt.refresh_from_db()
        self.assertNotIn('secrets', self.attempt.error_code)

    def test_disabled_after_queue_is_cancelled_without_external_call(self):
        from siteos_conversations.delivery import deliver_one
        ChannelAccount.objects.filter(pk=self.account.pk).update(send_enabled=False)
        transport = Mock()
        self.assertEqual(deliver_one(self.workspace.pk, self.attempt.pk, transport), 'cancelled')
        transport.assert_not_called()

    def test_other_workspace_cannot_claim_or_send(self):
        from siteos_conversations.delivery import deliver_one
        from django.core.exceptions import PermissionDenied
        transport = Mock()
        with self.assertRaises(PermissionDenied):
            deliver_one(self.other.pk, self.attempt.pk, transport)
        transport.assert_not_called()
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.status, 'queued')

    def test_claimed_result_is_never_blindly_replayed(self):
        from siteos_conversations.delivery import deliver_one
        DeliveryAttempt.objects.filter(pk=self.attempt.pk).update(status='claimed')
        transport = Mock()
        self.assertEqual(deliver_one(self.workspace.pk, self.attempt.pk, transport), 'claimed')
        transport.assert_not_called()

    def test_revoked_membership_cancels_queued_reply_before_network(self):
        from siteos_conversations.delivery import deliver_one
        self.member.role = 'viewer'
        self.member.save(update_fields=['role'])
        transport = Mock(return_value=SimpleNamespace(external_message_id='must-not-send'))
        self.assertEqual(deliver_one(self.workspace.pk, self.attempt.pk, transport), 'cancelled')
        transport.assert_not_called()

    def test_expired_claim_is_reconciled_unknown_without_replaying(self):
        from siteos_conversations.delivery import reconcile_claim, deliver_one
        DeliveryAttempt.objects.filter(pk=self.attempt.pk).update(status='claimed',
            lease_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(reconcile_claim(self.workspace.pk, self.attempt.pk), 'unknown')
        transport = Mock()
        self.assertEqual(deliver_one(self.workspace.pk, self.attempt.pk, transport), 'unknown')
        transport.assert_not_called()
        self.message.refresh_from_db()
        self.assertEqual(self.message.state, 'unknown')

    def test_live_claim_and_accepted_attempt_are_not_reconciled(self):
        from siteos_conversations.delivery import reconcile_claim
        DeliveryAttempt.objects.filter(pk=self.attempt.pk).update(status='claimed',
            lease_expires_at=timezone.now() + timedelta(minutes=2))
        self.assertEqual(reconcile_claim(self.workspace.pk, self.attempt.pk), 'claimed')
        DeliveryAttempt.objects.filter(pk=self.attempt.pk).update(status='accepted',
            lease_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(reconcile_claim(self.workspace.pk, self.attempt.pk), 'accepted')

    def test_expired_claim_cannot_start_network_after_reconciliation(self):
        from siteos_conversations.delivery import _claim, _perform, reconcile_claim
        state, token = _claim(self.workspace.pk, self.attempt.pk)
        DeliveryAttempt.objects.filter(pk=self.attempt.pk).update(
            lease_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(reconcile_claim(self.workspace.pk, self.attempt.pk), 'unknown')
        transport = Mock()
        self.assertEqual(_perform(self.workspace.pk, self.attempt.pk, token, transport), 'unknown')
        transport.assert_not_called()
