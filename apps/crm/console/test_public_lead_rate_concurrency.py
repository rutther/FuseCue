"""A public lead's configured per-site/IP limit also applies under contention."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import timedelta
import json
import threading
from unittest import skipUnless
from unittest.mock import patch

from django.db import close_old_connections, connection
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from console import test_public_lead_postgresql_concurrency as capture_tests
from leads import services
from leads.models import ConsentRecord, LeadEventOutbox, LeadFormDefinition, LeadSubmission, SalesTeam
from sitecore.models import Site, SiteLocale


@skipUnless(connection.vendor == 'postgresql', 'Real PostgreSQL connections are required for quota concurrency.')
@override_settings(SITEOS_LEAD_RATE_LIMIT_COUNT=1, SITEOS_LEAD_RATE_LIMIT_MINUTES=10)
class PostgreSQLRateLimitConcurrencyTests(TransactionTestCase):
    unmanaged_models = capture_tests.PostgreSQLLeadCaptureConcurrencyTests.unmanaged_models

    @classmethod
    def setUpClass(cls):
        existing = set(connection.introspection.table_names())
        cls.created_models = []
        try:
            with connection.schema_editor() as editor:
                for model in cls.unmanaged_models:
                    if model._meta.db_table not in existing:
                        editor.create_model(model)
                        cls.created_models.append(model)
                        existing.add(model._meta.db_table)
            super().setUpClass()
        except Exception:
            with connection.schema_editor() as editor:
                for model in reversed(cls.created_models):
                    editor.delete_model(model)
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            super().tearDownClass()
        finally:
            with connection.schema_editor() as editor:
                for model in reversed(cls.created_models):
                    editor.delete_model(model)

    def _fixture_teardown(self):
        # Run in a disposable test DB. Managed-table flush alone cannot
        # truncate auth tables referenced by the unmanaged authoritative SQL.
        # Cases own distinct IPs/payloads and count only their own synthetic rows.
        return None

    def setUp(self):
        self.site, _ = Site.objects.get_or_create(code='siteos_demo', defaults={
            'name': 'Synthetic rate-limit site', 'base_url': 'https://example.test',
            'default_locale': 'en', 'enabled': True, 'config_json': {},
        })
        self.locale, _ = SiteLocale.objects.get_or_create(site=self.site, locale_code='en', defaults={
            'label': 'English', 'direction': 'ltr', 'is_default': True, 'enabled': True, 'sort_order': 10,
        })
        SalesTeam.objects.get_or_create(site=self.site, code='default', defaults={'name': 'Default', 'enabled': True})
        self.forms = []
        for suffix in ('a', 'b'):
            form, _ = LeadFormDefinition.objects.get_or_create(site=self.site, code=f'rate-concurrency-{suffix}', defaults={
                'locale': None, 'name': f'Synthetic rate {suffix}', 'category': 'sales', 'channel': 'website',
                'scope_type': 'site', 'scope_value': '*', 'status': 'active', 'capi_enabled': False,
                'notify_emails': 'never-send@example.test', 'form_schema': {}, 'config_json': {'sales_team_code': 'default'},
            })
            self.forms.append(form)

    def payload(self, label, attempt):
        return {
            'full_name': f'Synthetic quota {label}', 'email': f'quota-{label}@example.test', 'phone': '',
            'company': 'Synthetic quota company', 'country': 'United Arab Emirates',
            'message': f'Synthetic inquiry {label}', 'source_url': 'https://example.test/contact/',
            'route_path': '/contact/', 'client_event_id': attempt,
            'form_started_at': (timezone.now() - timedelta(seconds=5)).isoformat(), 'website': '',
            'consent': {'contact': True, 'privacy_notice': True, 'marketing': False, 'policy_version': 'test-only'},
            'extra_fields': {'inquiry_type': 'new_line', 'product_category': 'water',
                             'capacity': '12000 BPH', 'site_language': 'en'},
        }

    def submit(self, form, ip, payload):
        close_old_connections()
        try:
            response = Client().post(reverse('console:public_lead_submit', args=[form.code]) + '?locale=en',
                                     json.dumps(payload), content_type='application/json', REMOTE_ADDR=ip)
            return response.status_code, response.json()
        finally:
            close_old_connections()

    def test_same_ip_quota_different_forms_retry_and_other_ips(self):
        a, b = self.forms
        cases = (
            ('different_content', (a, a), ('203.0.113.10', '203.0.113.10'), ('content-1', 'content-2'),
             ('00000000-0000-4000-8000-000000000011', '00000000-0000-4000-8000-000000000012'), [200, 429], 1),
            ('different_forms', (a, b), ('203.0.113.20', '203.0.113.20'), ('forms-1', 'forms-2'),
             ('00000000-0000-4000-8000-000000000021', '00000000-0000-4000-8000-000000000022'), [200, 429], 1),
            ('same_attempt_retry', (a, a), ('203.0.113.30', '203.0.113.30'), ('retry', 'retry'),
             ('00000000-0000-4000-8000-000000000031', '00000000-0000-4000-8000-000000000031'), [200, 200], 1),
            ('different_ips', (a, a), ('203.0.113.40', '203.0.113.41'), ('ips-1', 'ips-2'),
             ('00000000-0000-4000-8000-000000000041', '00000000-0000-4000-8000-000000000042'), [200, 200], 2),
        )
        for name, forms, ips, labels, attempts, expected_statuses, expected_rows in cases:
            with self.subTest(case=name):
                barrier = threading.Barrier(2, timeout=10)
                local = threading.local()
                original_lock = services._acquire_dedupe_lock

                def enter_first_lock(key):
                    # Old code reaches here only after both outside counts.
                    # New code can meet here before its first protected check.
                    # Do not barrier again after one thread owns a quota lock.
                    if not getattr(local, 'entered', False):
                        local.entered = True
                        barrier.wait()
                    return original_lock(key)

                jobs = [(forms[index], ips[index], self.payload(labels[index], attempts[index])) for index in (0, 1)]
                with patch('leads.services._acquire_dedupe_lock', side_effect=enter_first_lock), \
                     patch('leads.notifications.send_submission_notification', return_value=False), \
                     ThreadPoolExecutor(max_workers=2) as executor:
                    futures = [executor.submit(self.submit, *job) for job in jobs]
                    results = [future.result(timeout=15) for future in futures]
                self.assertEqual(sorted(status for status, _ in results), expected_statuses, results)
                owned = LeadSubmission.objects.filter(site=self.site, client_ip__in=ips, form__in=self.forms)
                self.assertEqual(owned.count(), expected_rows)
                self.assertEqual(ConsentRecord.objects.filter(submission__in=owned).count(), expected_rows * 3)
                self.assertEqual(LeadEventOutbox.objects.filter(submission__in=owned).count(), 0)
                if 429 in expected_statuses:
                    self.assertEqual(next(body for status, body in results if status == 429)['code'], 'rate_limited')
                if name == 'same_attempt_retry':
                    self.assertEqual(sorted(body['duplicate'] for _status, body in results), [False, True])
                    self.assertEqual(len({body['submission_key'] for _status, body in results}), 1)

    def test_other_ip_can_finish_while_first_ip_is_paused_before_insert(self):
        first_at_insert = threading.Event()
        release_first = threading.Event()
        original_create = LeadSubmission.objects.create

        def hold_first(**values):
            if values.get('client_ip') == '198.51.100.10':
                first_at_insert.set()
                if not release_first.wait(10):
                    raise AssertionError('Test did not release first synthetic request')
            return original_create(**values)

        with patch.object(LeadSubmission.objects, 'create', side_effect=hold_first), \
             patch('leads.notifications.send_submission_notification', return_value=False), \
             ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(self.submit, self.forms[0], '198.51.100.10',
                                    self.payload('independent-first', '00000000-0000-4000-8000-000000000051'))
            second_finished_before_release = False
            try:
                self.assertTrue(first_at_insert.wait(5))
                second = executor.submit(self.submit, self.forms[0], '198.51.100.11',
                                         self.payload('independent-second', '00000000-0000-4000-8000-000000000052'))
                try:
                    second_result = second.result(timeout=3)
                    second_finished_before_release = True
                except TimeoutError:
                    second_result = None
            finally:
                release_first.set()
            first_result = first.result(timeout=5)
            if second_result is None:
                second_result = second.result(timeout=5)
        self.assertTrue(second_finished_before_release, 'An unrelated IP must not share the first IP quota lock')
        self.assertEqual([first_result[0], second_result[0]], [200, 200])
        self.assertEqual(LeadSubmission.objects.filter(client_ip__in=['198.51.100.10', '198.51.100.11'],
                                                       site=self.site, form__in=self.forms).count(), 2)
