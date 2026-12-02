import hashlib
import hmac
import json
from django.test import TestCase
from django.utils import timezone
from service_tests.test_workspace import WorkspaceFixture
from siteos_conversations.models import ChannelAccount, Conversation, Message, DeliveryAttempt
from service.channel_accounts import create_whatsapp, set_switches


class WebhookTests(WorkspaceFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.wa = create_whatsapp(self.context, inbox_id=self.inbox.pk, name='Webhook synthetic', provider='meta',
            provider_scope='123456789', api_version='v24.0', display_identity='Synthetic',
            values={'token': 'synthetic', 'app_secret': 'synthetic-app', 'verify_token': 'synthetic-verify'},
            idempotency_key='webhook-account')
        self.wa = set_switches(self.context, account_id=self.wa.pk, receive=True, send=True,
            expected_revision=self.wa.revision, idempotency_key='webhook-enable')
        self.url = f'/webhooks/whatsapp/{self.wa.account_key}/{self.wa.active_binding_id}/'

    def envelope(self, *, number='123456789', status=None):
        value = {'metadata': {'phone_number_id': number}}
        if status:
            value['statuses'] = [status]
        else:
            value['messages'] = [{'id': 'wamid.synthetic-inbound', 'from': '15550000001',
                'type': 'text', 'text': {'body': 'Synthetic webhook text'}, 'timestamp': str(int(timezone.now().timestamp()))}]
        return {'object': 'whatsapp_business_account', 'entry': [{'id': 'waba',
            'changes': [{'field': 'messages', 'value': value}]}]}

    def post(self, body, valid=True):
        raw = json.dumps(body).encode()
        signature = hmac.new(b'synthetic-app', raw, hashlib.sha256).hexdigest() if valid else 'invalid'
        return self.client.post(self.url, raw, content_type='application/json', HTTP_X_HUB_SIGNATURE_256='sha256='+signature)

    def test_challenge_requires_original_verification_token(self):
        self.assertEqual(self.client.get(self.url, {'hub.mode': 'subscribe', 'hub.verify_token': 'wrong',
            'hub.challenge': '123'}).status_code, 403)
        response = self.client.get(self.url, {'hub.mode': 'subscribe', 'hub.verify_token': 'synthetic-verify',
            'hub.challenge': '123'})
        self.assertEqual(response.content, b'123')

    def test_invalid_signature_or_wrong_number_cannot_enter_queue(self):
        from identity.models import ChannelWebhookReceipt
        self.assertEqual(self.post(self.envelope(), valid=False).status_code, 403)
        self.assertEqual(self.post(self.envelope(number='different-number')).status_code, 403)
        self.assertEqual(ChannelWebhookReceipt.objects.count(), 0)

    def test_authenticated_duplicate_is_durable_before_processing_and_deduplicates(self):
        from identity.models import ChannelWebhookReceipt
        from service.channel_webhooks import process_pending
        body = self.envelope()
        for _ in range(2):
            self.assertEqual(self.post(body).status_code, 200)
        receipt = ChannelWebhookReceipt.objects.get()
        self.assertNotIn(b'Synthetic webhook text', bytes(receipt.sealed))
        self.assertFalse(Conversation.objects.filter(account=self.wa).exists())
        process_pending()
        process_pending()
        self.assertEqual(Message.objects.filter(conversation__account=self.wa).count(), 1)
        receipt.refresh_from_db()
        self.assertEqual(receipt.state, 'processed')
        self.assertEqual(bytes(receipt.sealed), b'')

    def test_paused_receiving_keeps_authenticated_queue_until_reenabled(self):
        from identity.models import ChannelWebhookReceipt
        from service.channel_webhooks import process_pending
        ChannelAccount.objects.filter(pk=self.wa.pk).update(receive_enabled=False)
        self.assertEqual(self.post(self.envelope()).status_code, 200)
        process_pending()
        self.assertEqual(ChannelWebhookReceipt.objects.get().state, 'pending')
        ChannelAccount.objects.filter(pk=self.wa.pk).update(receive_enabled=True)
        process_pending()
        self.assertEqual(ChannelWebhookReceipt.objects.get().state, 'processed')

    def test_status_is_scoped_and_never_regresses_read_to_delivered(self):
        from service.channel_webhooks import process_pending
        self.post(self.envelope())
        process_pending()
        thread = Conversation.objects.get(account=self.wa)
        message = Message.objects.create(conversation=thread, binding=self.wa.active_binding,
            direction='outbound', state='sent', body='Synthetic outgoing', occurred_at=timezone.now())
        DeliveryAttempt.objects.create(message=message, binding=self.wa.active_binding,
            status='accepted', external_message_id='wamid.outgoing')
        for state in ('read', 'delivered', 'sent'):
            self.post(self.envelope(status={'id': 'wamid.outgoing', 'status': state,
                'recipient_id': '15550000001', 'timestamp': str(int(timezone.now().timestamp()))}))
            process_pending()
        message.refresh_from_db()
        self.assertEqual(message.state, 'read')

    def test_privacy_restriction_suppresses_queued_body(self):
        from identity.models import ChannelWebhookReceipt
        from service.channel_webhooks import process_pending
        self.post(self.envelope())
        Conversation.objects.create(account=self.wa, external_contact_id='15550000001', privacy_state='restricted')
        process_pending()
        receipt = ChannelWebhookReceipt.objects.get()
        self.assertEqual(receipt.state, 'suppressed')
        self.assertEqual(bytes(receipt.sealed), b'')
        self.assertFalse(Message.objects.filter(conversation__account=self.wa).exists())

    def test_signed_preference_stop_blocks_reply_before_background_processing(self):
        from service.channel_webhooks import _enqueue, process_pending
        self.post(self.envelope())
        process_pending()
        event = {'event_type': 'contact_preference', 'wa_id': '15550000001', 'preference': 'stop',
            'preference_timestamp': timezone.now().isoformat(), 'preference_timestamp_unit': 'rfc3339'}
        _enqueue(self.wa.active_binding, [event])
        thread = Conversation.objects.get(account=self.wa)
        self.assertIsNotNone(thread.opted_out_at)
        from siteos_conversations import outbound
        self.assertFalse(outbound.can_reply(thread))

    def test_older_resume_cannot_undo_newer_preference_stop(self):
        from service.channel_webhooks import _enqueue, process_pending
        events = [{'event_type': 'contact_preference', 'wa_id': '15550000001', 'preference': state,
            'preference_timestamp': timestamp, 'preference_timestamp_unit': 'rfc3339'}
            for state, timestamp in [('stop', '2026-11-12T08:00:00Z'), ('resume', '2026-11-12T07:00:00Z')]]
        _enqueue(self.wa.active_binding, events)
        process_pending()
        self.assertIsNotNone(Conversation.objects.get(account=self.wa).opted_out_at)
