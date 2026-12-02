from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from service_tests.test_workspace import WorkspaceFixture
from siteos_conversations.models import ChannelAccount


class ChannelAccountTests(WorkspaceFixture, TestCase):
    def create(self, key='number-one', number='123456789'):
        from service.channel_accounts import create_whatsapp
        return create_whatsapp(self.context, inbox_id=self.inbox.pk, name='Synthetic WA', provider='meta',
            provider_scope=number, api_version='v24.0', display_identity='+1 555 000 0001',
            values={'token': 'synthetic-token', 'app_secret': 'synthetic-app', 'verify_token': 'synthetic-verify'},
            idempotency_key=key)

    def test_create_is_draft_and_idempotent_with_private_credentials(self):
        from identity.models import ChannelCredential
        account = self.create()
        self.assertEqual(self.create().pk, account.pk)
        self.assertEqual(ChannelCredential.objects.count(), 1)
        self.assertFalse(account.receive_enabled)
        self.assertFalse(account.send_enabled)
        self.assertEqual(account.channel, 'whatsapp')
        self.assertEqual(account.state, 'draft')
        self.assertNotIn('synthetic-token', str(account.active_binding.configuration))

    def test_duplicate_number_in_workspace_and_nonadmin_are_rejected(self):
        self.create()
        with self.assertRaises(ValidationError):
            self.create(key='another-account-same-number')
        self.member.role = 'manager'
        self.member.save()
        with self.assertRaises(PermissionDenied):
            self.create(key='unauthorized', number='999999999')

    def test_enable_pause_are_versioned_and_do_not_affect_other_accounts(self):
        from service.channel_accounts import set_switches
        from siteos_conversations.api import CommandConflict
        account = self.create()
        current = account.revision
        enabled = set_switches(self.context, account_id=account.pk, receive=True, send=True,
            expected_revision=current, idempotency_key='enable-one')
        self.assertTrue(enabled.send_enabled)
        with self.assertRaises(CommandConflict):
            set_switches(self.context, account_id=account.pk, receive=False, send=False,
                expected_revision=current, idempotency_key='stale-pause')
        paused = set_switches(self.context, account_id=account.pk, receive=False, send=False,
            expected_revision=enabled.revision, idempotency_key='pause-one')
        self.assertEqual(paused.state, 'paused')
        self.account.refresh_from_db()
        self.assertTrue(self.account.receive_enabled)

    def test_revoked_secret_cannot_enable_but_can_pause(self):
        from identity.models import ChannelCredential
        from service.channel_accounts import set_switches
        account = self.create()
        ChannelCredential.objects.update(enabled=False)
        with self.assertRaises(PermissionDenied):
            set_switches(self.context, account_id=account.pk, receive=True, send=True,
                expected_revision=account.revision, idempotency_key='invalid-enable')
        paused = set_switches(self.context, account_id=account.pk, receive=False, send=False,
            expected_revision=account.revision, idempotency_key='pause-revoked')
        self.assertFalse(paused.send_enabled)

    def test_account_setup_page_preserves_public_fields_but_never_echoes_secrets(self):
        url = self.root + 'accounts/new/'
        response = self.client.post(url, {'name': 'Synthetic UI number', 'inbox': self.inbox.pk,
            'provider': 'meta', 'provider_scope': 'bad-id', 'api_version': 'v24.0',
            'token': 'must-not-echo-this-token', 'app_secret': 'must-not-echo-app-secret',
            'verify_token': 'must-not-echo-verification-secret', 'idempotency_key': 'ui-create'})
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, 'Synthetic UI number', status_code=400)
        self.assertNotContains(response, 'must-not-echo', status_code=400)
        self.assertEqual(ChannelAccount.objects.count(), 1)

    def test_management_page_is_not_available_to_viewer(self):
        self.member.role = 'viewer'
        self.member.save()
        self.assertEqual(self.client.get(self.root + 'accounts/new/').status_code, 403)
