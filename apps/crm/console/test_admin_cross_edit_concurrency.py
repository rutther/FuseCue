"""Cross-admin updates serialize and recheck the waiting actor's authority."""
from concurrent.futures import ThreadPoolExecutor
import json
import threading
import time
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import close_old_connections, connection
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse

from console.access import GROUP_BY_ROLE, ROLE_CONTENT_OPS, ROLE_SYSTEM_ADMIN
from console.models import AuditLog
from console.system_forms import ConsoleUserForm
from console.system_versions import system_user_version_token
from sitecore.models import Site, SiteLocale


@skipUnless(connection.vendor == 'postgresql', 'Requires actual admin row/audit FK locks and sessions')
@override_settings(DEBUG=False, ALLOWED_HOSTS=['testserver'], SECURE_SSL_REDIRECT=False)
class AdminCrossEditConcurrencyTests(TransactionTestCase):
    def _fixture_teardown(self):
        # This single test owns its disposable full-SQL database.
        return None

    def test_waiting_demoted_admin_cannot_finish_cross_edit_or_deadlock(self):
        site = Site.objects.create(code='siteos_demo', name='Synthetic admin race', default_locale='en')
        SiteLocale.objects.create(site=site, locale_code='en', label='English', enabled=True, is_default=True)
        admin_group = Group.objects.get_or_create(name=GROUP_BY_ROLE[ROLE_SYSTEM_ADMIN])[0]
        Group.objects.get_or_create(name=GROUP_BY_ROLE[ROLE_CONTENT_OPS])
        users, clients = [], []
        for index in range(2):
            user = get_user_model().objects.create_user(username=f'cross-admin-{index}', password='synthetic-only')
            user.groups.add(admin_group)
            users.append(user)
            client = Client(raise_request_exception=False)
            client.force_login(user)
            clients.append(client)
        payloads = [{'role': ROLE_CONTENT_OPS, 'is_active': 'on', 'first_name': f'Synthetic target {1-index}',
            'last_name': '', 'email': '', 'new_password': '', 'confirm_password': '',
            'version': system_user_version_token(users[1-index])} for index in range(2)]
        staged, release, second_ready = threading.Event(), threading.Event(), threading.Event()
        metadata = [{}, {}]
        original_save = ConsoleUserForm.save

        def held_save(form, *args, **kwargs):
            if threading.get_ident() == metadata[0].get('thread'):
                staged.set()
                if not release.wait(8):
                    raise RuntimeError('Synthetic cross-edit release timed out')
            return original_save(form, *args, **kwargs)

        def worker(index):
            close_old_connections()
            try:
                metadata[index]['thread'] = threading.get_ident()
                with connection.cursor() as cursor:
                    cursor.execute('SELECT pg_backend_pid()')
                    metadata[index]['pid'] = cursor.fetchone()[0]
                    cursor.execute("SET lock_timeout = '8s'")
                if index == 1:
                    second_ready.set()
                return clients[index].post(reverse('console:system_user_edit', args=[users[1-index].pk]), payloads[index]).status_code
            finally:
                close_old_connections()

        with patch.object(ConsoleUserForm, 'save', held_save), ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(worker, 0)
            self.assertTrue(staged.wait(5), 'First authorized form did not reach save')
            second = pool.submit(worker, 1)
            blocked = False
            try:
                self.assertTrue(second_ready.wait(5))
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline and not second.done():
                    with connection.cursor() as cursor:
                        cursor.execute('SELECT cardinality(pg_blocking_pids(%s))', [metadata[1]['pid']])
                        blocked = bool(cursor.fetchone()[0])
                    if blocked:
                        break
                    time.sleep(.01)
            finally:
                release.set()
            statuses = [first.result(timeout=10), second.result(timeout=10)]
        self.assertNotEqual(metadata[0]['pid'], metadata[1]['pid'])
        self.assertTrue(blocked, 'The second real request never reached a lock conflict')
        self.assertEqual(statuses, [302, 403])
        # The full-SQL driver intentionally retains other tests' unique fixtures.
        # Count this reciprocal pair, not unrelated admins/audits in that database.
        self.assertEqual(get_user_model().objects.filter(pk__in=[user.pk for user in users],
            is_active=True, groups=admin_group).distinct().count(), 1)
        self.assertEqual(AuditLog.objects.filter(actor_user_id__in=[user.pk for user in users],
            action='console_user_updated').count(), 1)
        users[0].refresh_from_db()
        users[1].refresh_from_db()
        self.assertEqual(users[0].first_name, '')
        self.assertEqual(users[1].first_name, 'Synthetic target 1')
        self.assertTrue(users[0].groups.filter(pk=admin_group.pk).exists())
        self.assertFalse(users[1].groups.filter(pk=admin_group.pk).exists())
        self.assertEqual(clients[1].get(reverse('console:system_users')).status_code, 403)
        print('REAL_ADMIN_CROSS_EDIT ' + json.dumps({'pids': [m['pid'] for m in metadata], 'blocked': blocked, 'statuses': statuses}))
