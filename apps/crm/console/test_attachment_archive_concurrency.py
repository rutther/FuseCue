"""Two real request connections archive once, never create duplicate history."""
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

from console.access import GROUP_BY_ROLE, ROLE_SYSTEM_ADMIN
from console.models import AuditLog
from leads.models import Activity, Company, CrmAttachment
from sitecore.models import Site, SiteLocale


@skipUnless(connection.vendor == 'postgresql', 'Requires committed PostgreSQL archive request locks')
@override_settings(DEBUG=False, ALLOWED_HOSTS=['testserver'], SECURE_SSL_REDIRECT=False)
class AttachmentArchiveConcurrencyTests(TransactionTestCase):
    def _fixture_teardown(self):
        # This single test owns a fresh full-SQL database, destroyed by its driver.
        return None

    def test_two_operators_archive_once_with_one_activity_and_audit(self):
        site = Site.objects.create(code='siteos_demo', name='Synthetic archive race', default_locale='en')
        SiteLocale.objects.create(site=site, locale_code='en', label='English', enabled=True, is_default=True)
        group = Group.objects.get_or_create(name=GROUP_BY_ROLE[ROLE_SYSTEM_ADMIN])[0]
        clients = []
        for name in ('archive-first', 'archive-second'):
            user = get_user_model().objects.create_user(username=name, password='synthetic-only')
            user.groups.add(group)
            client = Client(raise_request_exception=False)
            client.force_login(user)
            clients.append(client)
        company = Company.objects.create(site=site, name='Synthetic', normalized_name='synthetic')
        row = CrmAttachment.objects.create(site=site, company=company, title='Synthetic',
            storage_path='synthetic/owned.txt', status='active')
        url = f'/admin/api/sales/attachments/{row.pk}/archive/'
        staged, release, second_ready = threading.Event(), threading.Event(), threading.Event()
        metadata = [{}, {}]
        original_save = CrmAttachment.save

        def held_save(instance, *args, **kwargs):
            if threading.get_ident() == metadata[0].get('thread') and instance.pk == row.pk:
                staged.set()
                if not release.wait(8):
                    raise RuntimeError('Synthetic archive release timed out')
            return original_save(instance, *args, **kwargs)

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
                return clients[index].post(url).status_code
            finally:
                close_old_connections()

        with patch.object(CrmAttachment, 'save', held_save), ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(worker, 0)
            self.assertTrue(staged.wait(5))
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
            statuses = [first.result(timeout=8), second.result(timeout=8)]
        self.assertNotEqual(metadata[0]['pid'], metadata[1]['pid'])
        self.assertTrue(blocked, 'Competing request did not wait on the attachment lock')
        self.assertEqual(statuses, [200, 404])
        row.refresh_from_db()
        self.assertEqual(row.status, 'archived')
        self.assertEqual(Activity.objects.filter(company=company, activity_type='file').count(), 1)
        self.assertEqual(AuditLog.objects.filter(action='crm_attachment_archived', entity_id=row.pk).count(), 1)
        print('REAL_ARCHIVE_INTERLEAVING ' + json.dumps({'pids': [m['pid'] for m in metadata], 'blocked': blocked, 'statuses': statuses}))
