"""Transient command failures preserve the original operation, not a new send."""
from unittest.mock import patch
from django.db import OperationalError
from django.test import TestCase, override_settings
from siteos_conversations import api, outbound
from siteos_conversations.models import Message, ChannelAccount
from .test_workspace import WorkspaceFixture


class CommandFeedbackTests(WorkspaceFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.client.raise_request_exception = False
        self.command_url = self.root + f'conversations/{self.thread.pk}/command/?scope=all'
        self.payload = {'action': 'note', 'body': 'Unconfirmed internal note <keep me>',
                        'expected_revision': self.thread.revision, 'idempotency_key': 'original-wait-note'}

    def assert_unconfirmed(self, response):
        self.assertEqual(response.status_code, 503)
        self.assertContains(response, '结果尚未确认', status_code=503)
        self.assertContains(response, 'Unconfirmed internal note &lt;keep me&gt;', status_code=503)
        self.assertContains(response, 'value="original-wait-note"', status_code=503)
        self.assertContains(response, f'name="expected_revision" value="{self.payload["expected_revision"]}"', status_code=503)
        self.assertNotContains(response, '内容未提交', status_code=503)
        self.assertIn('no-store', response['Cache-Control'])

    def test_unconfirmed_before_commit_keeps_input_and_same_operation_can_finish(self):
        with patch('siteos_conversations.api.add_note', side_effect=OperationalError('synthetic private db diagnostic')):
            response = self.client.post(self.command_url, self.payload)
        self.assert_unconfirmed(response)
        self.assertNotContains(response, 'synthetic private db diagnostic', status_code=503)
        self.assertFalse(Message.objects.filter(direction='internal').exists())
        self.assertEqual(self.client.post(self.command_url, self.payload).status_code, 302)
        self.assertEqual(Message.objects.filter(direction='internal').count(), 1)

    def test_lost_confirmation_after_domain_commit_replays_without_duplicate(self):
        add_note = api.add_note
        def lose_confirmation(*args, **kwargs):
            add_note(*args, **kwargs)
            raise OperationalError('synthetic connection lost after command')
        with patch('siteos_conversations.api.add_note', side_effect=lose_confirmation):
            response = self.client.post(self.command_url, self.payload)
        self.assert_unconfirmed(response)
        self.assertEqual(Message.objects.filter(direction='internal').count(), 1)
        self.assertEqual(self.client.post(self.command_url, self.payload).status_code, 302)
        self.assertEqual(Message.objects.filter(direction='internal').count(), 1)

    def test_replay_still_rejects_revoked_membership(self):
        with patch('siteos_conversations.api.add_note', side_effect=OperationalError('synthetic')):
            self.assert_unconfirmed(self.client.post(self.command_url, self.payload))
        self.member.enabled = False
        self.member.save()
        self.assertEqual(self.client.post(self.command_url, self.payload).status_code, 403)
        self.assertFalse(Message.objects.filter(direction='internal').exists())

    @override_settings(CONVERSATIONS_OUTBOUND_POLICIES={'whatsapp': 'siteos_whatsapp.policy.validate_text'})
    def test_lost_reply_confirmation_replays_one_queued_message_without_sending(self):
        ChannelAccount.objects.filter(pk=self.account.pk).update(channel='whatsapp', send_enabled=True)
        self.thread.external_contact_id = '15550000001'
        self.thread.save()
        self.payload['action'] = 'reply'
        queue_text = outbound.queue_text
        def lose_confirmation(*args, **kwargs):
            queue_text(*args, **kwargs)
            raise OperationalError('synthetic lost reply acknowledgement')
        with patch('siteos_conversations.outbound.queue_text', side_effect=lose_confirmation):
            self.assert_unconfirmed(self.client.post(self.command_url, self.payload))
        self.assertEqual(self.client.post(self.command_url, self.payload).status_code, 302)
        self.assertEqual(Message.objects.filter(direction='outbound', state='queued').count(), 1)
        self.assertFalse(Message.objects.exclude(state__in=('received', 'queued')).exists())
