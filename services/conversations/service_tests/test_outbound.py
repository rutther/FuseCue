"""Persistent submission contract. No provider/network IO in these tests."""
from datetime import timedelta
from django.test import TestCase, override_settings
from django.utils import timezone
from siteos_conversations.models import ChannelAccount, DeliveryAttempt, Message
from service_tests.test_workspace import WorkspaceFixture
import json


@override_settings(CONVERSATIONS_OUTBOUND_POLICIES={
    'whatsapp': 'siteos_whatsapp.policy.validate_text'})
class OutboundTests(WorkspaceFixture, TestCase):
    def setUp(self):
        super().setUp()
        ChannelAccount.objects.filter(pk=self.account.pk).update(channel='whatsapp', send_enabled=True)
        self.thread.external_contact_id = '15550000001'
        self.thread.save(update_fields=['external_contact_id'])
        self.url = f'/api/v1/workspaces/{self.workspace.pk}/conversations/{self.thread.pk}/send/'
        self.payload = {'body': 'A synthetic reply', 'expected_revision': self.thread.revision}

    def send(self, payload=None, key='reply-one'):
        return self.client.post(self.url, json.dumps(payload or self.payload), content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=key)

    def test_send_is_persisted_once_and_reports_queued_not_delivered(self):
        for _ in range(2):
            result = self.send()
            self.assertEqual(result.status_code, 202)
            self.assertEqual(result.json()['result_message']['state'], 'queued')
        self.assertEqual(Message.objects.filter(direction='outbound').count(), 1)
        attempt = DeliveryAttempt.objects.get()
        self.assertEqual(attempt.status, 'queued')
        self.assertEqual(attempt.message.binding_id, attempt.binding_id)
        self.assertEqual(attempt.message.parameters['text']['body'], self.payload['body'])
        self.assertEqual(attempt.message.parameters['to'], '15550000001')

    def test_same_key_changed_body_and_stale_revision_do_not_queue(self):
        self.assertEqual(self.send().status_code, 202)
        self.assertEqual(self.send({**self.payload, 'body': 'changed'}).status_code, 409)
        self.assertEqual(self.send(key='stale').status_code, 409)
        self.assertEqual(DeliveryAttempt.objects.count(), 1)

    def test_disabled_account_cannot_send(self):
        ChannelAccount.objects.filter(pk=self.account.pk).update(send_enabled=False)
        self.assertEqual(self.send().status_code, 403)
        self.assertFalse(DeliveryAttempt.objects.exists())

    def test_opted_out_contact_and_viewer_cannot_send(self):
        self.thread.opted_out_at = timezone.now()
        self.thread.save(update_fields=['opted_out_at'])
        self.assertEqual(self.send().status_code, 403)
        self.thread.opted_out_at = None
        self.thread.save(update_fields=['opted_out_at'])
        self.member.role = 'viewer'
        self.member.save()
        self.assertEqual(self.send().status_code, 403)
        self.assertFalse(DeliveryAttempt.objects.exists())

    def test_closed_window_or_unapproved_channel_does_not_queue(self):
        self.thread.last_inbound_at = timezone.now() - timedelta(hours=25)
        self.thread.save(update_fields=['last_inbound_at'])
        self.assertEqual(self.send().status_code, 400)
        self.thread.last_inbound_at = timezone.now()
        self.thread.save(update_fields=['last_inbound_at'])
        ChannelAccount.objects.filter(pk=self.account.pk).update(channel='uninstalled-channel')
        self.assertEqual(self.send().status_code, 403)
        self.assertFalse(DeliveryAttempt.objects.exists())

    def test_detail_only_advertises_reply_for_available_account(self):
        detail = self.url.removesuffix('send/')
        self.assertIn('reply', self.client.get(detail).json()['actions'])
        ChannelAccount.objects.filter(pk=self.account.pk).update(send_enabled=False)
        self.assertNotIn('reply', self.client.get(detail).json()['actions'])
