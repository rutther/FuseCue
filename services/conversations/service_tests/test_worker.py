from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch
from django.core.management import call_command
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from siteos_conversations import outbound
from siteos_conversations.models import ChannelAccount, DeliveryAttempt
from service_tests.test_workspace import WorkspaceFixture


@override_settings(CONVERSATIONS_OUTBOUND_POLICIES={'whatsapp': 'siteos_whatsapp.policy.validate_text'})
class WorkerTests(WorkspaceFixture, TransactionTestCase):
    def setUp(self):
        super().setUp()
        guard = override_settings(CONVERSATIONS_COMMAND_GUARD='service.business_admission.command_guard')
        guard.enable()
        self.addCleanup(guard.disable)
        admission = patch('service.business_admission.admission_state', return_value=True)
        admission.start()
        self.addCleanup(admission.stop)
        ChannelAccount.objects.filter(pk=self.account.pk).update(channel='whatsapp', send_enabled=True)
        link = self.thread.account.active_binding.connection
        link.provider = 'meta'
        link.save()
        self.thread.external_contact_id = '15550000001'
        self.thread.save()
        self.message = outbound.queue_text(self.context, self.thread.pk, body='Synthetic worker send',
            expected_revision=self.thread.revision, idempotency_key='worker-send')
        self.attempt = DeliveryAttempt.objects.get(message=self.message)

    def test_once_command_drains_queued_message_but_does_not_send_twice(self):
        with patch('service.channel_runtime.send', return_value=SimpleNamespace(external_message_id='wamid.worker')) as send:
            output = StringIO()
            call_command('conversation_worker', once=True, stdout=output)
            call_command('conversation_worker', once=True, stdout=output)
            self.assertEqual(send.call_count, 1)
            self.assertNotIn('Synthetic worker send', output.getvalue())
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.status, 'accepted')

    def test_restarted_worker_reports_expired_claim_without_sending(self):
        DeliveryAttempt.objects.filter(pk=self.attempt.pk).update(status='claimed',
            lease_expires_at=timezone.now() - timedelta(minutes=1))
        with patch('service.channel_runtime.send') as send:
            call_command('conversation_worker', once=True, stdout=StringIO())
            send.assert_not_called()
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.status, 'unknown')

    def test_maintenance_and_workspace_scope_preserve_queue(self):
        with patch('service.channel_runtime.send') as send:
            call_command('conversation_worker', once=True, workspace=self.other.pk, stdout=StringIO())
            with patch('service.business_admission.allowed', return_value=False):
                call_command('conversation_worker', once=True, stdout=StringIO())
            send.assert_not_called()
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.status, 'queued')

    def test_worker_failure_preserves_root_category_without_exception_text_or_send(self):
        import json
        import os
        from django.db import OperationalError
        from django.core.management.base import CommandError
        reader, writer = os.pipe()
        try:
            with patch('service.worker_diagnostics._writer', writer), \
                    patch('service.channel_runtime.send') as send, \
                    patch('identity.management.commands.conversation_worker.process_pending',
                          side_effect=OperationalError('SECRET-WORKER-DIAGNOSTIC-CANARY')):
                with self.assertRaises(CommandError) as error:
                    call_command('conversation_worker', once=True, stdout=StringIO())
                send.assert_not_called()
            os.close(writer);writer = None
            data = os.read(reader, 4096)
            self.assertEqual(json.loads(data), {'category': 'OperationalError'})
            self.assertNotIn('CANARY', str(error.exception))
            self.assertNotIn(b'CANARY', data)
            self.attempt.refresh_from_db()
            self.assertEqual(self.attempt.status, 'queued')
        finally:
            os.close(reader)
            if writer is not None:os.close(writer)
