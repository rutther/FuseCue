"""Retention edits must not silently overwrite another administrator's save."""

from concurrent.futures import ThreadPoolExecutor
import threading
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import close_old_connections, connection
from django.test import Client, TransactionTestCase
from django.urls import reverse

from console.access import GROUP_BY_ROLE, ROLE_SYSTEM_ADMIN
from console.models import AuditLog
from console.privacy_versions import retention_policy_version_token
from leads.models import RetentionPolicy
from marketing.models import MarketingIntegration, MarketingProvider
from sitecore.models import Site, SiteLocale


@skipUnless(connection.vendor == 'postgresql', 'Real PostgreSQL connections are required.')
class RetentionConcurrentSaveTests(TransactionTestCase):
    unmanaged_models = (Site, SiteLocale, MarketingProvider, MarketingIntegration, RetentionPolicy, AuditLog)

    @classmethod
    def setUpClass(cls):
        existing = set(connection.introspection.table_names())
        cls.created_models = []
        with connection.schema_editor() as editor:
            for model in cls.unmanaged_models:
                if model._meta.db_table not in existing:
                    editor.create_model(model)
                    cls.created_models.append(model)
                    existing.add(model._meta.db_table)
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        try:
            super().tearDownClass()
        finally:
            with connection.schema_editor() as editor:
                for model in reversed(cls.created_models):
                    editor.delete_model(model)

    def _fixture_teardown(self):
        # This one-test transaction class runs in a disposable database, as
        # does the public-capture concurrency contract. Managed-table flush
        # alone cannot truncate auth tables referenced by unmanaged SQL.
        # Run this class in its own fresh DB; the runner destroys that DB.
        return None

    def test_two_administrators_same_version_save_once_and_reject_stale_edit(self):
        site = Site.objects.create(code='siteos_demo', name='Synthetic retention concurrency',
                                   base_url='https://example.test', default_locale='en', enabled=True, config_json={})
        SiteLocale.objects.create(site=site, locale_code='en', label='English', direction='ltr',
                                  is_default=True, enabled=True, sort_order=10)
        policy, _ = RetentionPolicy.objects.update_or_create(site=site, defaults={
            'enabled': True, 'lead_pii_retention_days': 7, 'inbound_payload_retention_days': 30,
            'outbox_payload_retention_days': 60, 'privacy_request_retention_days': 730,
            'whatsapp_message_retention_days': 45, 'whatsapp_media_retention_days': 30,
            'config_json': {'synthetic': 'preserve'},
        })
        group = Group.objects.create(name=GROUP_BY_ROLE[ROLE_SYSTEM_ADMIN])
        clients = []
        for index in range(2):
            user = get_user_model().objects.create_user(username=f'retention-admin-{index}')
            user.groups.add(group)
            client = Client(enforce_csrf_checks=True, raise_request_exception=False)
            client.force_login(user)
            client.cookies['csrftoken'] = 'r' * 32
            clients.append(client)
        version = retention_policy_version_token(policy)
        barrier = threading.Barrier(2, timeout=10)
        audit_count = AuditLog.objects.filter(action='privacy_retention_policy_updated').count()

        def save(index):
            close_old_connections()
            try:
                days = (14, 21)[index]
                payload = {
                    'action': 'save_policy', 'version': version, 'enabled': 'on',
                    'lead_pii_retention_days': str(days), 'inbound_payload_retention_days': '31',
                    'outbox_payload_retention_days': '61', 'privacy_request_retention_days': '731',
                    'whatsapp_message_retention_days': '46', 'whatsapp_media_retention_days': '32',
                }
                barrier.wait()
                response = clients[index].post(reverse('console:retention_policy_update'), payload,
                                               HTTP_X_CSRFTOKEN='r' * 32)
                return response.status_code, days, response.json()
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(save, (0, 1)))
        self.assertEqual(sorted(status for status, _days, _body in results), [200, 409])
        winner = next(days for status, days, _body in results if status == 200)
        policy.refresh_from_db()
        self.assertEqual(policy.lead_pii_retention_days, winner)
        self.assertEqual(policy.config_json, {'synthetic': 'preserve'})
        self.assertEqual(AuditLog.objects.filter(action='privacy_retention_policy_updated').count(), audit_count + 1)
