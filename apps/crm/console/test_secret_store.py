"""Independent vault key and real-pgcrypto preservation contracts."""
import os
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import DatabaseError, connection, transaction
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from .secret_store import load_secret, secret_exists, secret_last4, secret_vault_master_key, store_secret


@override_settings(SECRET_KEY='synthetic-signing-key')
class VaultMasterKeyTests(SimpleTestCase):
    def test_missing_independent_key_never_falls_back_to_signing_environment(self):
        with patch.dict(os.environ, {'SITEOS_SECRET_VAULT_KEY': '', 'SITEOS_ADMIN_SECRET_KEY': 'synthetic-signing-key'}):
            with self.assertRaises(ValueError) as caught:
                secret_vault_master_key()
        self.assertIn('SITEOS_SECRET_VAULT_KEY', str(caught.exception))
        self.assertNotIn('synthetic-signing-key', str(caught.exception))

    def test_whitespace_independent_key_is_missing_not_a_fallback(self):
        with patch.dict(os.environ, {'SITEOS_SECRET_VAULT_KEY': ' \t\n ', 'SITEOS_ADMIN_SECRET_KEY': 'synthetic-signing-key'}):
            with self.assertRaises(ValueError):
                secret_vault_master_key()

    def test_explicit_actual_signing_key_reuse_is_rejected_without_echo(self):
        with patch.dict(os.environ, {'SITEOS_SECRET_VAULT_KEY': ' synthetic-signing-key ',
                                    'SITEOS_ADMIN_SECRET_KEY': 'irrelevant-env-signing'}):
            with self.assertRaises(ValueError) as caught:
                secret_vault_master_key()
        self.assertNotIn('synthetic-signing-key', str(caught.exception))

    def test_independent_key_preserves_existing_trimmed_bytes(self):
        with patch.dict(os.environ, {'SITEOS_SECRET_VAULT_KEY': ' independent-vault-test-key '}):
            self.assertEqual(secret_vault_master_key(), 'independent-vault-test-key')

    def test_signing_rotation_does_not_change_independent_vault_key(self):
        with patch.dict(os.environ, {'SITEOS_SECRET_VAULT_KEY': 'independent-vault-test-key'}):
            for signing_key in ('synthetic-signing-first', 'synthetic-signing-second'):
                with override_settings(SECRET_KEY=signing_key):
                    self.assertEqual(secret_vault_master_key(), 'independent-vault-test-key')

    def test_unicode_key_is_preserved_without_normalization(self):
        with patch.dict(os.environ, {'SITEOS_SECRET_VAULT_KEY': '独立密钥-e\u0301', 'SITEOS_ADMIN_SECRET_KEY': ''}):
            self.assertEqual(secret_vault_master_key(), '独立密钥-e\u0301')

    def test_empty_reference_does_not_require_key_or_access_database(self):
        with patch.dict(os.environ, {'SITEOS_SECRET_VAULT_KEY': '', 'SITEOS_ADMIN_SECRET_KEY': ''}):
            self.assertEqual(load_secret(''), '')
            self.assertFalse(secret_exists(''))
            self.assertEqual(secret_last4(''), '')


@skipUnless(connection.vendor == 'postgresql', 'Requires full-SQL pgcrypto vault ciphertext')
class VaultKeyPostgresTests(TestCase):
    def setUp(self):
        self.ref = 'synthetic:independent-vault'
        self.plaintext = 'synthetic-credential-1234'
        store_secret(secret_key=self.ref, plaintext=self.plaintext, updated_by='synthetic-only')
        self.ciphertext = self._ciphertext()

    def _ciphertext(self):
        with connection.cursor() as cursor:
            cursor.execute('SELECT secret_cipher FROM admin_secret_store WHERE secret_key=%s', [self.ref])
            return bytes(cursor.fetchone()[0])

    def test_missing_independent_key_refuses_read_and_write_before_any_sql(self):
        with patch.dict(os.environ, {'SITEOS_SECRET_VAULT_KEY': ''}):
            with CaptureQueriesContext(connection) as queries:
                with self.assertRaises(ValueError):
                    store_secret(secret_key=self.ref, plaintext='must-not-overwrite', updated_by='synthetic-only')
                with self.assertRaises(ValueError):
                    load_secret(self.ref)
            self.assertEqual(len(queries), 0)
        self.assertEqual(self._ciphertext(), self.ciphertext)
        self.assertEqual(load_secret(self.ref), self.plaintext)

    def test_explicit_signing_key_refuses_read_and_write_before_any_sql(self):
        with patch.dict(os.environ, {'SITEOS_SECRET_VAULT_KEY': settings.SECRET_KEY}):
            with CaptureQueriesContext(connection) as queries:
                with self.assertRaises(ValueError):
                    store_secret(secret_key=self.ref, plaintext='must-not-overwrite', updated_by='synthetic-only')
                with self.assertRaises(ValueError):
                    load_secret(self.ref)
            self.assertEqual(len(queries), 0)
        self.assertEqual(self._ciphertext(), self.ciphertext)

    def test_real_independent_cipher_survives_django_signing_rotation(self):
        for signing_key in ('synthetic-rotated-signing-first', 'synthetic-rotated-signing-second'):
            with override_settings(SECRET_KEY=signing_key):
                self.assertEqual(load_secret(self.ref), self.plaintext)
                self.assertEqual(self._ciphertext(), self.ciphertext)

    def test_wrong_independent_key_preserves_cipher_and_caller_transaction(self):
        with patch.dict(os.environ, {'SITEOS_SECRET_VAULT_KEY': 'synthetic-wrong-independent-vault-key'}):
            with self.assertRaises(DatabaseError):
                with transaction.atomic():
                    load_secret(self.ref)
        self.assertEqual(self._ciphertext(), self.ciphertext)
        self.assertEqual(load_secret(self.ref), self.plaintext)

    def test_metadata_remains_available_without_decryption_key(self):
        with patch.dict(os.environ, {'SITEOS_SECRET_VAULT_KEY': ''}):
            self.assertTrue(secret_exists(self.ref))
            self.assertEqual(secret_last4(self.ref), '1234')
        self.assertEqual(self._ciphertext(), self.ciphertext)

    def _smtp_client(self):
        from django.contrib.auth import get_user_model
        from sitecore.models import Site, SiteLocale
        user = get_user_model().objects.create_superuser(username='synthetic-vault-admin', password='synthetic-only')
        site = Site.objects.create(code='siteos_demo', name='Synthetic vault UI', default_locale='en', enabled=True)
        SiteLocale.objects.create(site=site, locale_code='en', label='English', enabled=True, is_default=True)
        self.client.force_login(user)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend', EMAIL_HOST='',
                       EMAIL_HOST_USER='', EMAIL_HOST_PASSWORD='', DEFAULT_FROM_EMAIL='sender@example.invalid')
    def test_missing_key_smtp_get_and_post_remain_usable_without_writes_or_send(self):
        from django.urls import reverse
        self._smtp_client()
        data = {'action': 'save_test', 'enabled': 'on', 'host': 'smtp.example.invalid', 'port': 465,
                'security': 'ssl', 'username': 'sender@example.invalid', 'from_email': 'sender@example.invalid',
                'password': 'synthetic-must-not-echo-password', 'test_recipient': 'recipient@example.invalid'}
        with patch.dict(os.environ, {'SITEOS_SECRET_VAULT_KEY': ''}), patch(
            'console.views.send_smtp_test_notification', side_effect=AssertionError('No SMTP handoff permitted')):
            try:
                get_response = self.client.get(reverse('console:smtp_settings'))
                post_response = self.client.post(reverse('console:smtp_settings'), data)
            except ValueError as exc:
                self.fail(f'Vault refusal must leave SMTP settings renderable: {exc}')
        self.assertEqual(get_response.status_code, 200)
        self.assertContains(get_response, 'SITEOS_SECRET_VAULT_KEY')
        self.assertEqual(post_response.status_code, 200)
        self.assertContains(post_response, 'SITEOS_SECRET_VAULT_KEY')
        self.assertContains(post_response, 'smtp.example.invalid')
        self.assertNotContains(post_response, 'synthetic-must-not-echo-password')
        self.assertEqual(self._ciphertext(), self.ciphertext)
        self.assertFalse(secret_exists('email:smtp_config'))
        self.assertFalse(secret_exists('email:smtp_password'))

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend', EMAIL_HOST='smtp.example.invalid',
                       EMAIL_HOST_USER='sender@example.invalid', EMAIL_HOST_PASSWORD='synthetic-env-password',
                       DEFAULT_FROM_EMAIL='sender@example.invalid', EMAIL_PORT=465, EMAIL_USE_SSL=True, EMAIL_USE_TLS=False)
    def test_ready_environment_smtp_is_not_disabled_by_missing_unused_vault_key(self):
        from leads.email_delivery import load_runtime_email_config
        with patch.dict(os.environ, {'SITEOS_SECRET_VAULT_KEY': ''}):
            config = load_runtime_email_config()
        self.assertTrue(config.ready)
        self.assertEqual(config.source, 'environment')
