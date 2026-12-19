"""Failed uploads own only their new blob, never a committed/shared file."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import tempfile
import threading
from unittest import skipUnless
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, close_old_connections, connection
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from console.crm_files import resolve_private_attachment_path, store_crm_attachment
from leads.models import Company, CrmAttachment
from sitecore.models import Site


CONTENT = b'Synthetic attachment ownership test; never customer data.'


def fail_insert(**kwargs):
    # Exercise a real broken PostgreSQL transaction, not a mock exception type.
    with connection.cursor() as cursor:
        cursor.execute('SELECT 1/0')


def upload(site, company, *, title='Synthetic upload'):
    return store_crm_attachment(site=site, uploaded_file=SimpleUploadedFile('audit.txt', CONTENT),
                                title=title, uploaded_by=None, target={'company': company})


@skipUnless(connection.vendor == 'postgresql', 'Requires full-SQL PostgreSQL file/row compensation')
class CrmAttachmentOwnershipTests(TestCase):
    def setUp(self):
        self.site_a = Site.objects.create(code='attachment_owner_a', name='Synthetic A')
        self.site_b = Site.objects.create(code='attachment_owner_b', name='Synthetic B')
        self.company_a = Company.objects.create(site=self.site_a, name='Synthetic A', normalized_name='synthetic a')
        self.company_b = Company.objects.create(site=self.site_b, name='Synthetic B', normalized_name='synthetic b')
        self.directory = tempfile.TemporaryDirectory(prefix='newcrown-attachment-ownership-')
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.root_patch = patch('console.crm_files.attachment_storage_root', return_value=self.root)
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)

    def files(self):
        return {path.relative_to(self.root).as_posix(): path.read_bytes()
                for path in self.root.rglob('*') if path.is_file() and
                '.pending-uploads' not in path.relative_to(self.root).parts}

    def test_failed_other_site_upload_preserves_committed_file_and_row(self):
        kept = upload(self.site_a, self.company_a)
        before = self.files(), list(CrmAttachment.objects.order_by('pk').values())
        with patch.object(CrmAttachment.objects, 'create', side_effect=fail_insert):
            with self.assertRaises(DatabaseError) as failure:
                upload(self.site_b, self.company_b)
        self.assertEqual(failure.exception.__cause__.sqlstate, '22012')
        self.assertEqual((self.files(), list(CrmAttachment.objects.order_by('pk').values())), before)
        self.assertEqual(resolve_private_attachment_path(kept.storage_path).read_bytes(), CONTENT)

    def test_old_deterministic_path_is_not_overwritten_or_removed(self):
        digest = hashlib.sha256(CONTENT).hexdigest()
        now = timezone.now()
        relative = f'{now:%Y}/{now:%m}/{digest[:20]}-audit.txt'
        path = self.root / relative
        path.parent.mkdir(parents=True)
        path.write_bytes(CONTENT)
        CrmAttachment.objects.create(site=self.site_a, company=self.company_a, sha256=digest,
                                     storage_path=relative, original_name='audit.txt', file_size_bytes=len(CONTENT))
        before = self.files(), list(CrmAttachment.objects.values())
        with patch.object(CrmAttachment.objects, 'create', side_effect=fail_insert):
            with self.assertRaises(DatabaseError) as failure:
                upload(self.site_b, self.company_b)
        self.assertEqual(failure.exception.__cause__.sqlstate, '22012')
        self.assertEqual((self.files(), list(CrmAttachment.objects.values())), before)

    def test_failed_same_site_duplicate_keeps_existing_blob(self):
        upload(self.site_a, self.company_a)
        before = self.files(), list(CrmAttachment.objects.values())
        with patch.object(CrmAttachment.objects, 'create', side_effect=fail_insert):
            with self.assertRaises(DatabaseError) as failure:
                upload(self.site_a, self.company_a)
        self.assertEqual(failure.exception.__cause__.sqlstate, '22012')
        self.assertEqual((self.files(), list(CrmAttachment.objects.values())), before)

    def test_missing_shared_legacy_blob_repair_survives_failed_new_row(self):
        digest = hashlib.sha256(CONTENT).hexdigest()
        relative = 'legacy/shared-audit.txt'
        for site, company in ((self.site_a, self.company_a), (self.site_b, self.company_b)):
            CrmAttachment.objects.create(site=site, company=company, storage_path=relative,
                                         sha256=digest, original_name='audit.txt', file_size_bytes=len(CONTENT))
        before = list(CrmAttachment.objects.order_by('pk').values())
        with patch.object(CrmAttachment.objects, 'create', side_effect=fail_insert):
            with self.assertRaises(DatabaseError) as failure:
                upload(self.site_b, self.company_b)
        self.assertEqual(failure.exception.__cause__.sqlstate, '22012')
        self.assertEqual(list(CrmAttachment.objects.order_by('pk').values()), before)
        self.assertEqual(self.files(), {relative: CONTENT})

    def test_new_failed_upload_leaves_no_unreferenced_blob(self):
        with patch.object(CrmAttachment.objects, 'create', side_effect=fail_insert):
            with self.assertRaises(DatabaseError) as failure:
                upload(self.site_a, self.company_a)
        self.assertEqual(failure.exception.__cause__.sqlstate, '22012')
        self.assertEqual(self.files(), {})
        self.assertFalse(CrmAttachment.objects.filter(site__in=[self.site_a, self.site_b]).exists())

    def test_competing_legacy_restoration_is_not_overwritten(self):
        relative = 'legacy/restoration-winner.txt'
        CrmAttachment.objects.create(site=self.site_a, company=self.company_a, storage_path=relative,
                                     sha256=hashlib.sha256(CONTENT).hexdigest())
        path = self.root / relative
        real_exists = Path.exists
        winner = {}

        def exists(candidate):
            if candidate == path and not winner:
                # Deterministic other writer wins after the missing-file check.
                path.parent.mkdir(parents=True)
                path.write_bytes(CONTENT)
                os.utime(path, (1234567890, 1234567890))
                winner['identity'] = (path.stat().st_ino, path.stat().st_mtime_ns)
                return False
            return real_exists(candidate)

        with patch.object(Path, 'exists', new=exists):
            row = upload(self.site_a, self.company_a)
        self.assertEqual(row.storage_path, relative)
        self.assertEqual((path.stat().st_ino, path.stat().st_mtime_ns), winner['identity'],
                         'Competing restored file was replaced or overwritten')
        self.assertEqual(self.files(), {relative: CONTENT})

    def test_stream_failure_removes_only_its_partial_file(self):
        upload(self.site_a, self.company_a)
        before = self.files(), list(CrmAttachment.objects.values())
        failed_file = SimpleUploadedFile('partial.txt', CONTENT)

        def chunks():
            yield b'partial synthetic'
            raise OSError('Synthetic stream failure')

        with patch.object(failed_file, 'chunks', side_effect=chunks):
            with self.assertRaisesMessage(OSError, 'Synthetic stream failure'):
                store_crm_attachment(site=self.site_b, uploaded_file=failed_file, title='Synthetic',
                                     uploaded_by=None, target={'company': self.company_b})
        self.assertEqual((self.files(), list(CrmAttachment.objects.values())), before)

    def test_serial_same_site_dedup_and_private_path_contract_remain(self):
        first = upload(self.site_a, self.company_a)
        second = upload(self.site_a, self.company_a)
        self.assertNotEqual(first.pk, second.pk)
        self.assertEqual(first.storage_path, second.storage_path)
        self.assertEqual(first.sha256, hashlib.sha256(CONTENT).hexdigest())
        self.assertEqual(first.file_size_bytes, len(CONTENT))
        self.assertEqual(first.original_name, 'audit.txt')
        self.assertEqual(resolve_private_attachment_path(second.storage_path).read_bytes(), CONTENT)
        self.assertEqual(len(self.files()), 1)


@skipUnless(connection.vendor == 'postgresql', 'Requires two committed PostgreSQL connections')
class CrmAttachmentConcurrentOwnershipTests(TransactionTestCase):
    def _fixture_teardown(self):
        # Run this one-test class in its own fresh full-SQL disposable database;
        # managed-table flush alone cannot truncate the unmanaged FK graph.
        return None

    def test_committed_parallel_upload_survives_other_upload_sql_failure(self):
        manager = CrmAttachment.objects
        real_create = manager.create
        for same_site in (True, False):
            with self.subTest(same_site=same_site), tempfile.TemporaryDirectory(
                    prefix='newcrown-attachment-concurrent-') as directory:
                site_a = Site.objects.create(code=f'attachment_concurrent_{int(same_site)}_a', name='Synthetic A')
                site_b = site_a if same_site else Site.objects.create(
                    code='attachment_concurrent_0_b', name='Synthetic B')
                company_a = Company.objects.create(site=site_a, name='Synthetic A', normalized_name='synthetic a')
                company_b = Company.objects.create(site=site_b, name='Synthetic B', normalized_name='synthetic b')
                first_staged, second_committed = threading.Event(), threading.Event()

                def create(**kwargs):
                    if kwargs['title'] == 'Fails after competing commit':
                        first_staged.set()
                        if not second_committed.wait(10):
                            raise AssertionError('Competing upload did not commit')
                        fail_insert(**kwargs)
                    return real_create(**kwargs)

                def execute(fails):
                    close_old_connections()
                    try:
                        with connection.cursor() as cursor:
                            cursor.execute('SELECT pg_backend_pid()')
                            pid = cursor.fetchone()[0]
                        if not fails and not first_staged.wait(10):
                            raise AssertionError('First upload did not stage')
                        try:
                            result = upload(site_a if fails else site_b, company_a if fails else company_b,
                                            title='Fails after competing commit' if fails else 'Successful commit')
                        except DatabaseError as error:
                            if not fails:
                                raise
                            if getattr(error.__cause__, 'sqlstate', None) != '22012':
                                raise AssertionError('Cleanup masked the original PostgreSQL failure') from error
                            return pid, None
                        if not fails:
                            second_committed.set()
                        return pid, result.pk
                    finally:
                        close_old_connections()

                with patch('console.crm_files.attachment_storage_root', return_value=Path(directory)), \
                     patch.object(manager, 'create', side_effect=create), ThreadPoolExecutor(max_workers=2) as executor:
                    first = executor.submit(execute, True)
                    second = executor.submit(execute, False)
                    failed_pid, failed_id = first.result(timeout=20)
                    successful_pid, successful_id = second.result(timeout=20)
                self.assertIsNone(failed_id)
                self.assertNotEqual(failed_pid, successful_pid)
                row = CrmAttachment.objects.get(pk=successful_id)
                self.assertTrue((Path(directory) / row.storage_path).is_file(),
                                'The failed competing upload deleted the committed blob')
                self.assertEqual((Path(directory) / row.storage_path).read_bytes(), CONTENT)
                self.assertEqual(CrmAttachment.objects.filter(site__in=[site_a, site_b]).count(), 1)
                self.assertEqual(sum(path.is_file() for path in Path(directory).rglob('*')), 1)
