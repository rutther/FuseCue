from types import SimpleNamespace
from unittest.mock import patch
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase, override_settings
from service_tests.test_workspace import WorkspaceFixture


class ChannelRuntimeTests(WorkspaceFixture, TestCase):
    def store(self):
        from service.channel_credentials import store
        return store(self.context, provider='meta', values={'token': 'synthetic-provider-token',
            'app_secret': 'synthetic-app-secret', 'verify_token': 'synthetic-verify'},
            idempotency_key='secret-one')

    def binding(self):
        ref = self.store()
        binding = self.thread.account.active_binding
        binding.credential_ref = ref
        binding.provider_scope = '123456789'
        binding.configuration = {'api_version': 'v24.0'}
        binding.connection.provider = 'meta'
        binding.connection.save()
        binding.save()
        return binding

    def test_secret_is_encrypted_scoped_and_replay_does_not_duplicate(self):
        from identity.models import ChannelCredential
        from service.channel_credentials import resolve
        ref = self.store()
        self.assertEqual(self.store(), ref)
        row = ChannelCredential.objects.get()
        self.assertNotIn(b'synthetic-provider-token', bytes(row.sealed))
        self.assertEqual(resolve(self.workspace.pk, 'meta', ref)['token'], 'synthetic-provider-token')
        for scope, provider in ((self.other.pk, 'meta'), (self.workspace.pk, 'ycloud')):
            with self.assertRaises(PermissionDenied):
                resolve(scope, provider, ref)
        with self.assertRaises(PermissionDenied):
            resolve(self.workspace.pk, 'meta', 'env:CONVERSATIONS_SECRET_KEY')

    def test_revoked_admin_cannot_store_secret_and_conflicting_replay_fails(self):
        from service.channel_credentials import store
        from siteos_conversations.api import CommandConflict
        self.store()
        with self.assertRaises(CommandConflict):
            store(self.context, provider='meta', values={'token': 'changed', 'app_secret': 'synthetic-app-secret',
                'verify_token': 'synthetic-verify'}, idempotency_key='secret-one')
        self.member.role = 'agent'
        self.member.save()
        with self.assertRaises(PermissionDenied):
            self.store()

    def test_swapped_ciphertext_and_changed_key_are_rejected_without_regeneration(self):
        from identity.models import ChannelCredential
        from service.channel_credentials import resolve
        ref = self.store()
        row = ChannelCredential.objects.get()
        row.workspace = self.other
        row.save()
        with self.assertRaises(PermissionDenied):
            resolve(self.other.pk, 'meta', ref)
        row.workspace = self.workspace
        row.save()
        with override_settings(SECRET_KEY='different-synthetic-key-for-rotation', SECRET_KEY_FALLBACKS=[]):
            with self.assertRaises(PermissionDenied):
                resolve(self.workspace.pk, 'meta', ref)
        self.assertEqual(ChannelCredential.objects.count(), 1)

    def test_transport_uses_binding_identity_and_never_uses_arbitrary_endpoint(self):
        from service.channel_runtime import send
        binding = self.binding()
        payload = {'messaging_product': 'whatsapp', 'to': '15550000001', 'type': 'text', 'text': {'body': 'Synthetic'}}
        with patch('siteos_whatsapp.graph.GraphWhatsAppCloudClient') as client:
            client.return_value.send_message.return_value = SimpleNamespace(external_message_id='wamid.fixture')
            self.assertEqual(send(binding, payload, 'fixed-key').external_message_id, 'wamid.fixture')
            self.assertEqual(client.call_args.kwargs['phone_number_id'], '123456789')
            self.assertEqual(client.call_args.kwargs['token'], 'synthetic-provider-token')
            client.return_value.send_message.assert_called_once_with(payload=payload, idempotency_key='fixed-key')

    def test_provider_ambiguity_stays_unknown_but_explicit_rejection_is_distinct(self):
        from service.channel_runtime import send
        from siteos_conversations.delivery import DeliveryRejected
        from siteos_whatsapp.types import WhatsAppCloudError
        binding = self.binding()
        with patch('siteos_whatsapp.graph.GraphWhatsAppCloudClient') as client:
            client.return_value.send_message.side_effect = WhatsAppCloudError('synthetic', ambiguous=True)
            with self.assertRaises(WhatsAppCloudError):
                send(binding, {}, 'key')
            client.return_value.send_message.side_effect = WhatsAppCloudError('synthetic', http_status=400)
            with self.assertRaises(DeliveryRejected):
                send(binding, {}, 'key')
