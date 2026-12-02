from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone
from service_tests.test_workspace import WorkspaceFixture
from siteos_conversations.models import ChannelAccount, DeliveryAttempt, Message


class ChannelTemplateTests(WorkspaceFixture, TestCase):
    def setUp(self):
        super().setUp()
        ChannelAccount.objects.filter(pk=self.account.pk).update(channel='whatsapp', send_enabled=True)
        self.thread.external_contact_id = '15550000001'
        self.thread.last_inbound_at = timezone.now() - timedelta(days=2)
        self.thread.save()
        self.thread.refresh_from_db()
        self.definition = {'id': 'template-one', 'name': 'order_update', 'language': 'en_US',
            'status': 'APPROVED', 'category': 'UTILITY', 'components': [
                {'type': 'BODY', 'text': 'Hello {{1}}, your order is ready.'}]}

    def imported(self):
        from service.channel_templates import refresh
        with patch('service.channel_templates.fetch', return_value=self.definition):
            return refresh(self.context, self.account.pk, waba_id='12345', name='order_update', language='en_US')

    def test_provider_template_is_scoped_and_queue_works_outside_text_window(self):
        from service.channel_templates import queue, validate_message
        template = self.imported()
        values = {'template_body_1': 'Synthetic customer'}
        first = queue(self.context, self.thread.pk, template_id=template.pk, values=values,
            expected_revision=self.thread.revision, idempotency_key='template-send-one')
        replay = queue(self.context, self.thread.pk, template_id=template.pk, values=values,
            expected_revision=self.thread.revision, idempotency_key='template-send-one')
        self.assertEqual(first.pk, replay.pk)
        self.assertEqual(DeliveryAttempt.objects.count(), 1)
        self.assertEqual(first.parameters['type'], 'template')
        self.assertEqual(first.body, 'Hello Synthetic customer, your order is ready.')
        self.thread.refresh_from_db()
        binding, payload = validate_message(self.thread, first)
        self.assertEqual(payload, first.parameters)
        self.assertEqual(binding.pk, first.binding_id)

    def test_disabled_changed_or_stale_template_never_dispatches(self):
        from service.channel_templates import queue, validate_message
        template = self.imported()
        message = queue(self.context, self.thread.pk, template_id=template.pk,
            values={'template_body_1': 'Synthetic'}, expected_revision=self.thread.revision,
            idempotency_key='template-two')
        template.status = 'PAUSED'
        template.save()
        with self.assertRaises(ValidationError):
            validate_message(self.thread, message)
        template.status = 'APPROVED'
        template.synced_at = timezone.now() - timedelta(days=2)
        template.save()
        with self.assertRaises(ValidationError):
            validate_message(self.thread, message)

    def test_other_account_and_missing_variables_do_not_create_messages(self):
        from service.channel_templates import queue
        template = self.imported()
        # Other workspace cannot use this conversation or its catalog.
        from identity.access import context_for
        from identity.models import Membership
        from django.core.exceptions import PermissionDenied
        Membership.objects.create(workspace=self.other, user=self.user, role='admin')
        with self.assertRaises(PermissionDenied):
            queue(context_for(self.user, self.other.pk), self.thread.pk, template_id=template.pk,
                values={'template_body_1': 'X'}, expected_revision=0, idempotency_key='wrong-site')
        with self.assertRaises(ValidationError):
            queue(self.context, self.thread.pk, template_id=template.pk, values={},
                expected_revision=self.thread.revision, idempotency_key='missing-variable')
        self.assertEqual(Message.objects.filter(direction='outbound').count(), 0)

    def test_import_does_not_claim_unsupported_media_or_authentication_ready(self):
        from service.channel_templates import composer
        self.definition['components'].insert(0, {'type': 'HEADER', 'format': 'IMAGE'})
        template = self.imported()
        self.assertTrue(composer(template)['unsupported_reason'])

    def test_provider_revalidation_failure_never_calls_send(self):
        from service.channel_templates import queue
        from service.channel_runtime import send
        from siteos_conversations.delivery import DeliveryRejected
        template = self.imported()
        message = queue(self.context, self.thread.pk, template_id=template.pk,
            values={'template_body_1': 'Synthetic'}, expected_revision=self.thread.revision,
            idempotency_key='template-three')
        transport = Mock()
        with patch('service.channel_runtime.client_for', return_value=transport), patch(
                'service.channel_templates.fetch', return_value={**self.definition, 'status': 'PAUSED'}):
            with self.assertRaises(DeliveryRejected):
                send(message.binding, message.parameters, str(message.message_key))
        transport.send_message.assert_not_called()

    def test_approved_meta_template_keeps_callback_reference_at_transport_boundary(self):
        from service.channel_runtime import send
        from service.channel_templates import queue

        connection = self.thread.account.active_binding.connection
        connection.provider = 'meta'
        connection.save(update_fields=['provider'])
        template = self.imported()
        message = queue(self.context, self.thread.pk, template_id=template.pk,
            values={'template_body_1': 'Synthetic'}, expected_revision=self.thread.revision,
            idempotency_key='template-with-reference')
        reference = 'cv1:synthetic-template-attempt'
        key = str(message.message_key)
        queued = {**message.parameters, '_siteos_delivery_reference': reference}
        transport = Mock()
        with patch('service.channel_runtime.client_for', return_value=transport), patch(
                'service.channel_templates.fetch', return_value=self.definition):
            send(message.binding, queued, key)
        transport.send_message.assert_called_once_with(
            payload={**message.parameters, 'biz_opaque_callback_data': reference}, idempotency_key=key)
        message.refresh_from_db()
        self.assertNotIn('biz_opaque_callback_data', message.parameters)

    def test_composer_page_uses_provider_fields_and_preserves_rejected_draft(self):
        template = self.imported()
        url = self.root + f'conversations/{self.thread.pk}/template/'
        response = self.client.get(url, {'template': template.pk})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'template_body_1')
        response = self.client.post(url, {'template_id': template.pk, 'template_body_1': 'Keep synthetic draft',
            'expected_revision': 999, 'idempotency_key': 'ui-stale'})
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, 'Keep synthetic draft', status_code=409)
        self.assertFalse(DeliveryAttempt.objects.exists())

    def test_template_read_page_never_sends_to_customer(self):
        url = self.root + f'accounts/{self.account.pk}/templates/'
        with patch('service.channel_templates.fetch', return_value=self.definition):
            response = self.client.post(url, {'waba_id': '12345', 'name': 'order_update', 'language': 'en_US'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'APPROVED')
        self.assertFalse(DeliveryAttempt.objects.exists())
