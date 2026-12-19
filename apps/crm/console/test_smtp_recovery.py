"""SMTP recovery over authenticated/CSRF-protected HTTP and real pgcrypto rows."""
import json
import os
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection, transaction
from django.test import Client, TestCase, override_settings

from console.access import GROUP_BY_ROLE, ROLE_SALES
from console.models import AuditLog
from console.secret_store import delete_secret, load_secret, secret_exists, store_secret
from leads.email_delivery import SMTP_CONFIG_SECRET_KEY, SMTP_PASSWORD_SECRET_KEY, load_runtime_email_config
from sitecore.models import Site, SiteLocale


@skipUnless(connection.vendor == 'postgresql', 'Requires retained SMTP ciphertext and full-SQL recovery')
@override_settings(DEBUG=False, ALLOWED_HOSTS=['testserver'], SECURE_SSL_REDIRECT=False,
                   EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend', EMAIL_HOST='',
                   EMAIL_HOST_USER='', EMAIL_HOST_PASSWORD='', DEFAULT_FROM_EMAIL='')
class SmtpRecoveryPostgresTests(TestCase):
    page = '/admin/system/email/'

    def setUp(self):
        site = Site.objects.create(code='siteos_demo', name='Synthetic SMTP recovery', default_locale='en')
        SiteLocale.objects.create(site=site, locale_code='en', label='English', enabled=True, is_default=True)
        self.admin = get_user_model().objects.create_superuser(username='smtp-recovery-admin', password='synthetic-only')
        self.client = Client(enforce_csrf_checks=True, raise_request_exception=False)
        self.client.force_login(self.admin)
        self.payload = {'enabled': True, 'host': 'smtp-old.example.invalid', 'port': 465, 'security': 'ssl',
                        'username': 'old@example.invalid', 'from_email': 'old@example.invalid', 'timeout': 8}
        self.password = 'synthetic-original-smtp-password'
        self.seed()
        self.assertEqual(self.client.get(self.page).status_code, 200)
        self.csrf = self.client.cookies['csrftoken'].value
        self.data = {'enabled': 'on', 'host': 'smtp-new.example.invalid', 'port': '465', 'security': 'ssl',
                     'username': 'new@example.invalid', 'from_email': 'new@example.invalid',
                     'password': 'synthetic-replacement-smtp-password', 'action': 'save_test',
                     'test_recipient': 'recipient@example.invalid'}

    def seed(self, plaintext=None):
        store_secret(secret_key=SMTP_CONFIG_SECRET_KEY,
                     plaintext=json.dumps(self.payload) if plaintext is None else plaintext, updated_by='synthetic-only')
        store_secret(secret_key=SMTP_PASSWORD_SECRET_KEY, plaintext=self.password, updated_by='synthetic-only')

    def snapshot(self):
        with connection.cursor() as cursor:
            cursor.execute('SELECT secret_key,secret_cipher,last4,updated_by,created_at,updated_at '
                           'FROM admin_secret_store WHERE secret_key IN (%s,%s) ORDER BY secret_key',
                           [SMTP_CONFIG_SECRET_KEY, SMTP_PASSWORD_SECRET_KEY])
            rows = [tuple(bytes(value) if isinstance(value, memoryview) else value for value in row)
                    for row in cursor.fetchall()]
        return rows, list(AuditLog.objects.order_by('pk').values())

    def request(self, method, data=None):
        # Bound each request to a savepoint so a pre-fix HTTP500 does not destroy
        # the test transaction needed to prove the retained rows are unchanged.
        with transaction.atomic():
            if method == 'get':
                response = self.client.get(self.page)
            else:
                response = self.client.post(self.page, data, HTTP_X_CSRFTOKEN=self.csrf)
            if response.status_code >= 500:
                transaction.set_rollback(True)
            return response

    def assert_refuses_without_rewrite(self):
        before = self.snapshot()
        with patch('console.views.send_smtp_test_notification', side_effect=AssertionError('No SMTP handoff permitted')):
            response = self.request('get')
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.context['smtp_settings_form'].vault_configuration_error)
            self.assertTrue('恢复' in response.content.decode(), 'Recovery guidance must be visible')
            response = self.request('post', self.data)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['smtp_settings_form'].non_field_errors())
        self.assertContains(response, self.data['host'])
        self.assertNotContains(response, self.password)
        self.assertNotContains(response, self.data['password'])
        self.assertEqual(self.snapshot(), before)

    def test_existing_smtp_rows_survive_missing_key_http_refusal(self):
        with patch.dict(os.environ, {'SITEOS_SECRET_VAULT_KEY': ''}):
            self.assert_refuses_without_rewrite()
        self.assertEqual(load_secret(SMTP_PASSWORD_SECRET_KEY), self.password)

    def test_existing_smtp_rows_survive_shared_signing_key_http_refusal(self):
        with patch.dict(os.environ, {'SITEOS_SECRET_VAULT_KEY': settings.SECRET_KEY}):
            self.assert_refuses_without_rewrite()
        self.assertEqual(load_secret(SMTP_PASSWORD_SECRET_KEY), self.password)

    def test_wrong_independent_key_renders_recovery_and_original_key_restores_readiness(self):
        before = self.snapshot()
        wrong_key = 'synthetic-wrong-independent-recovery-key'
        with patch.dict(os.environ, {'SITEOS_SECRET_VAULT_KEY': wrong_key}):
            self.assert_refuses_without_rewrite()
            self.assertNotContains(self.request('get'), wrong_key)
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(load_runtime_email_config().ready)
        self.assertEqual(self.request('get').status_code, 200)

    def test_invalid_json_or_shape_renders_recovery_without_credential_overwrite(self):
        for malformed in ('synthetic-invalid-json', '[]'):
            with self.subTest(stored=malformed):
                self.seed(malformed)
                self.assert_refuses_without_rewrite()

    def test_fault_post_shows_one_recovery_reason_not_duplicate_error_blocks(self):
        self.seed('synthetic-invalid-json')
        response = self.request('post', self.data)
        self.assertEqual(response.status_code, 200)
        reason = response.context['smtp_settings_form'].vault_configuration_error
        self.assertTrue(reason)
        self.assertEqual(response.content.decode().count(reason), 1)

    def test_invalid_runtime_config_blocks_overwriting_existing_smtp_pair(self):
        self.seed(json.dumps({**self.payload, 'port': 'synthetic-invalid-port'}))
        self.assert_refuses_without_rewrite()
        self.assertNotContains(self.request('get'), 'synthetic-invalid-port')

    def test_wrong_password_cipher_renders_recovery_without_poisoning_request_transaction(self):
        with connection.cursor() as cursor:
            cursor.execute('UPDATE admin_secret_store SET secret_cipher=%s WHERE secret_key=%s',
                           [b'synthetic-invalid-pgcrypto-cipher', SMTP_PASSWORD_SECRET_KEY])
        self.assert_refuses_without_rewrite()

    def test_explicit_confirmed_clear_with_wrong_key_removes_pair_and_audits_without_send(self):
        before_count = AuditLog.objects.count()
        with patch.dict(os.environ, {'SITEOS_SECRET_VAULT_KEY': 'synthetic-wrong-independent-recovery-key'}), patch(
            'console.views.send_smtp_test_notification', side_effect=AssertionError('Clear must not send')):
            response = self.request('post', {'action': 'clear', 'clear_stored_config': 'on'})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(secret_exists(SMTP_CONFIG_SECRET_KEY))
        self.assertFalse(secret_exists(SMTP_PASSWORD_SECRET_KEY))
        self.assertEqual(AuditLog.objects.count(), before_count + 1)
        self.assertEqual(AuditLog.objects.latest('pk').action, 'smtp_configuration_deleted')
        self.assertEqual(self.request('get').status_code, 200)

    def test_clear_without_confirmation_and_csrf_does_not_remove_credentials(self):
        before = self.snapshot()
        response = self.request('post', {'action': 'clear'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['smtp_settings_form'].errors)
        self.assertEqual(self.snapshot(), before)
        response = self.client.post(self.page, {'action': 'clear', 'clear_stored_config': 'on'})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.snapshot(), before)

    def test_confirmed_clear_ignores_unrelated_invalid_replacement_fields(self):
        with patch('console.views.send_smtp_test_notification', side_effect=AssertionError('Clear must not send')):
            response = self.request('post', {'action': 'clear', 'clear_stored_config': 'on',
                'host': 'unused', 'port': 'not-a-number', 'security': 'unused',
                'username': 'invalid-email', 'from_email': 'invalid-email', 'test_recipient': 'invalid-email'})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(secret_exists(SMTP_CONFIG_SECRET_KEY))
        self.assertFalse(secret_exists(SMTP_PASSWORD_SECRET_KEY))
        self.assertEqual(AuditLog.objects.latest('pk').action, 'smtp_configuration_deleted')

    def test_delete_second_sql_failure_rolls_back_both_rows_and_audit(self):
        before = self.snapshot()
        def fail_second(key):
            if key == SMTP_PASSWORD_SECRET_KEY:
                with connection.cursor() as cursor:
                    cursor.execute('SELECT 1/0')
            return delete_secret(key)
        with patch('console.email_forms.delete_secret', side_effect=fail_second):
            response = self.request('post', {**self.data, 'action': 'save', 'clear_stored_config': 'on'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['smtp_settings_form'].non_field_errors())
        self.assertEqual(self.snapshot(), before)

    def test_delete_audit_failure_rolls_back_pair(self):
        before = self.snapshot()
        with patch('console.views.record_audit', side_effect=ValueError('Synthetic audit failure')):
            response = self.request('post', {**self.data, 'action': 'save', 'clear_stored_config': 'on'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.snapshot(), before)

    def test_correct_configuration_save_commits_pair_without_echoing_password_in_audit(self):
        before_count = AuditLog.objects.count()
        response = self.request('post', {**self.data, 'action': 'save'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(json.loads(load_secret(SMTP_CONFIG_SECRET_KEY))['host'], self.data['host'])
        self.assertEqual(load_secret(SMTP_PASSWORD_SECRET_KEY), self.data['password'])
        self.assertEqual(AuditLog.objects.count(), before_count + 1)
        self.assertNotIn(self.data['password'], str(AuditLog.objects.latest('pk').metadata_json))

    def test_sales_and_anonymous_cannot_read_or_clear_smtp(self):
        sales = get_user_model().objects.create_user(username='smtp-recovery-sales')
        sales.groups.add(Group.objects.get_or_create(name=GROUP_BY_ROLE[ROLE_SALES])[0])
        before = self.snapshot()
        self.client.force_login(sales)
        with patch('console.email_forms.load_stored_smtp_settings', side_effect=AssertionError('Permission must run first')):
            self.assertEqual(self.request('get').status_code, 403)
            self.assertEqual(self.request('post', {'action': 'clear', 'clear_stored_config': 'on'}).status_code, 403)
        self.client.logout()
        self.assertEqual(self.request('get').status_code, 302)
        self.assertEqual(self.snapshot(), before)
