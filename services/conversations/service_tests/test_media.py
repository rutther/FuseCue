"""Private, nonempty media contracts; no platform or production data."""
import hashlib
import importlib
import importlib.util
import io
from pathlib import Path
import tempfile
import json
import os
import unittest

from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings
from siteos_conversations import api
from siteos_conversations.models import Attachment, Conversation
from service_tests.test_workspace import WorkspaceFixture


class PrivateMediaTests(WorkspaceFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.assertIsNotNone(importlib.util.find_spec('service.media'),
                             'Independent service lacks private media persistence')
        self.media = importlib.import_module('service.media')
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        Path(self.directory.name).chmod(0o700)
        self.options = override_settings(MEDIA_ROOT=self.directory.name,
            CONVERSATIONS_MEDIA_HEADROOM_BYTES=0, CONVERSATIONS_MEDIA_WORKSPACE_QUOTA=64,
            CONVERSATIONS_MEDIA_FILE_LIMIT=32)
        self.options.enable()
        self.addCleanup(self.options.disable)
        self.message = api.add_note(self.context, self.thread.pk, body='Synthetic file context',
            expected_revision=self.thread.revision, idempotency_key='media-note')

    def reserve(self, data=b'nonempty synthetic attachment', key='file-1'):
        return self.media.reserve(self.context, self.message.pk, key=key, filename='合同.pdf',
            content_type='application/pdf', size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest())

    @unittest.skipUnless(os.open in os.supports_dir_fd, 'POSIX descriptor IO required')
    def test_nonempty_roundtrip_is_private_scoped_and_quota_accounted(self):
        from identity.models import MediaQuota
        data = b'nonempty synthetic attachment'
        upload = self.reserve(data)
        quota = MediaQuota.objects.get(workspace=self.workspace)
        self.assertEqual((quota.used_bytes, quota.reserved_bytes), (0, len(data)))
        ready = self.media.upload(self.context, upload.pk, io.BytesIO(data))
        self.assertEqual(ready.status, 'ready')
        self.assertNotIn('合同', ready.storage_ref)
        with self.media.open_attachment(self.context, ready.pk) as stream:
            self.assertEqual(stream.read(), data)
        quota.refresh_from_db()
        self.assertEqual((quota.used_bytes, quota.reserved_bytes), (len(data), 0))
        self.assertEqual(self.client.get('/media/' + ready.storage_ref).status_code, 404)

    @unittest.skipUnless(os.open in os.supports_dir_fd, 'POSIX descriptor IO required')
    def test_replay_does_not_duplicate_rows_charge_or_overwrite(self):
        first = self.reserve()
        self.assertEqual(self.reserve().pk, first.pk)
        with self.assertRaises(api.CommandConflict):
            self.reserve(b'different', key='file-1')
        ready = self.media.upload(self.context, first.pk, io.BytesIO(b'nonempty synthetic attachment'))
        again = self.media.upload(self.context, first.pk, io.BytesIO(b'not allowed to overwrite'))
        self.assertEqual(again.pk, ready.pk)
        self.assertEqual(Attachment.objects.count(), 1)
        self.assertEqual(len(list(Path(self.directory.name).iterdir())), 1)

    def test_workspace_budget_counts_committed_reservations_before_any_file_write(self):
        self.reserve(b'x' * 32, key='first')
        self.reserve(b'y' * 32, key='second')
        with self.assertRaises(self.media.MediaCapacityError):
            self.reserve(b'z', key='third')
        self.assertEqual(Attachment.objects.count(), 2)
        self.assertEqual(list(Path(self.directory.name).iterdir()), [])

    @unittest.skipUnless(os.open in os.supports_dir_fd, 'POSIX descriptor IO required')
    def test_oversized_and_hash_mismatch_keep_hold_and_partial_bytes_private(self):
        from identity.models import MediaQuota
        upload = self.reserve(b'abcd')
        with self.assertRaises(self.media.MediaIntegrityError):
            self.media.upload(self.context, upload.pk, io.BytesIO(b'abcde'))
        upload.refresh_from_db()
        self.assertEqual(upload.state, 'failed')
        quota = MediaQuota.objects.get(workspace=self.workspace)
        self.assertEqual((quota.used_bytes, quota.reserved_bytes), (0, 4))
        with self.assertRaises(self.media.MediaIntegrityError):
            self.media.upload(self.context, upload.pk, io.BytesIO(b'abcd'))
        with self.assertRaises(PermissionDenied):
            self.media.open_attachment(self.context, upload.attachment_id)

    @unittest.skipUnless(os.open in os.supports_dir_fd, 'POSIX descriptor IO required')
    def test_wrong_same_length_hash_never_becomes_ready(self):
        upload = self.reserve(b'abcd')
        with self.assertRaises(self.media.MediaIntegrityError):
            self.media.upload(self.context, upload.pk, io.BytesIO(b'zzzz'))
        upload.attachment.refresh_from_db()
        self.assertNotEqual(upload.attachment.status, 'ready')

    @unittest.skipUnless(os.open in os.supports_dir_fd, 'POSIX descriptor IO required')
    def test_revoked_or_restricted_context_cannot_read_or_finalize(self):
        data = b'private'
        upload = self.reserve(data)
        ready = self.media.upload(self.context, upload.pk, io.BytesIO(data))
        Conversation.objects.filter(pk=self.thread.pk).update(privacy_state='restricted')
        with self.assertRaises(PermissionDenied):
            self.media.open_attachment(self.context, ready.pk)
        Conversation.objects.filter(pk=self.thread.pk).update(privacy_state='active')
        self.member.enabled = False
        self.member.save()
        with self.assertRaises(PermissionDenied):
            self.media.open_attachment(self.context, ready.pk)

    @unittest.skipUnless(os.open in os.supports_dir_fd, 'POSIX descriptor IO required')
    def test_cross_workspace_read_and_viewer_upload_are_denied(self):
        from identity.access import context_for
        from identity.models import Membership
        data = b'private'
        upload = self.reserve(data)
        ready = self.media.upload(self.context, upload.pk, io.BytesIO(data))
        Membership.objects.create(workspace=self.other, user=self.user, role='admin')
        with self.assertRaises(PermissionDenied):
            self.media.open_attachment(context_for(self.user, self.other.pk), ready.pk)
        self.member.role = 'viewer'
        self.member.save()
        with self.assertRaises(PermissionDenied):
            self.reserve(data, key='viewer')

    @unittest.skipUnless(os.open in os.supports_dir_fd, 'POSIX descriptor IO required')
    def test_replaced_root_and_symlink_blob_are_refused(self):
        data = b'private'
        upload = self.reserve(data)
        ready = self.media.upload(self.context, upload.pk, io.BytesIO(data))
        root = Path(self.directory.name)
        displaced = root.with_name(root.name + '-retained')
        root.rename(displaced)
        root.mkdir(mode=0o700)
        self.addCleanup(lambda: __import__('shutil').rmtree(displaced) if displaced.exists() else None)
        with self.assertRaises(self.media.MediaStorageError):
            self.media.open_attachment(self.context, ready.pk)
        root.rmdir()
        displaced.rename(root)
        original = root / ready.storage_ref
        retained = root / 'retained'
        original.rename(retained)
        try:
            original.symlink_to(retained)
        except OSError:
            self.skipTest('Symlink creation unavailable on this platform')
        with self.assertRaises(self.media.MediaStorageError):
            self.media.open_attachment(self.context, ready.pk)

    @unittest.skipUnless(os.open in os.supports_dir_fd, 'POSIX descriptor IO required')
    def test_stream_failure_is_retained_and_not_readable(self):
        class Interrupted:
            def read(self, size):
                raise OSError('Synthetic interrupted source')
        upload = self.reserve(b'private')
        with self.assertRaises(self.media.MediaStorageError):
            self.media.upload(self.context, upload.pk, Interrupted())
        upload.refresh_from_db()
        self.assertEqual(upload.state, 'failed')
        self.assertEqual(len(list(Path(self.directory.name).iterdir())), 1)

    def test_rest_reservation_replay_and_capacity_error_are_explicit(self):
        data = b'x' * 32
        url = f'/api/v1/workspaces/{self.workspace.pk}/messages/{self.message.pk}/attachments/'
        payload = {'filename': 'synthetic.pdf', 'content_type': 'application/pdf',
                   'size_bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
        def post(key):
            return self.client.post(url, json.dumps(payload), content_type='application/json',
                                     HTTP_IDEMPOTENCY_KEY=key)
        first = post('http-1')
        self.assertEqual(first.status_code, 201)
        self.assertEqual(post('http-1').json(), first.json())
        self.assertNotIn('storage_ref', first.json())
        self.assertEqual(post('http-2').status_code, 201)
        refused = post('http-3')
        self.assertEqual(refused.status_code, 507)
        self.assertEqual(refused.json()['error']['code'], 'media_capacity_exceeded')

    def test_openapi_documents_real_private_media_protocol(self):
        paths = self.client.get('/api/v1/openapi.json').json()['paths']
        base = '/api/v1/workspaces/{workspace_id}/'
        self.assertTrue(base + 'messages/{message_id}/attachments/' in paths, 'Private media protocol absent from OpenAPI')
        upload = paths[base + 'attachment-uploads/{upload_id}/']['put']
        self.assertIn('application/octet-stream', upload['requestBody']['content'])
        self.assertNotIn('Idempotency-Key', [p['name'] for p in upload['parameters']])
        self.assertIn('507', paths[base + 'messages/{message_id}/attachments/']['post']['responses'])
        self.assertIn('application/octet-stream', paths[base + 'attachments/{attachment_id}/content/']['get']['responses']['200']['content'])

    @unittest.skipUnless(os.open in os.supports_dir_fd, 'POSIX descriptor IO required')
    def test_http_upload_and_private_download_use_existing_person_authorization(self):
        data = b'private'
        upload = self.reserve(data)
        base = f'/api/v1/workspaces/{self.workspace.pk}/'
        sent = self.client.put(base + f'attachment-uploads/{upload.pk}/', data,
                               content_type='application/octet-stream')
        self.assertEqual(sent.status_code, 200)
        url = base + f'attachments/{upload.attachment_id}/content/'
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b''.join(response.streaming_content), data)
        # Django test Client's closing iterator already closes FileResponse and
        # isolates request_finished from the TestCase's outer DB transaction.
        # Closing it a second time spuriously closes that transaction on PG.
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(response['Content-Type'], 'application/octet-stream')
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')
        self.assertIn('attachment', response['Content-Disposition'])
        self.assertNotIn(self.directory.name, str(response.headers))
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 401)

    @unittest.skipUnless(os.open in os.supports_dir_fd, 'POSIX descriptor IO required')
    def test_equal_size_corruption_is_not_served(self):
        data = b'private'
        upload = self.reserve(data)
        ready = self.media.upload(self.context, upload.pk, io.BytesIO(data))
        path = Path(self.directory.name) / ready.storage_ref
        path.chmod(0o600)
        path.write_bytes(b'corrupt')
        with self.assertRaises(self.media.MediaIntegrityError):
            self.media.open_attachment(self.context, ready.pk)

    @unittest.skipUnless(os.open in os.supports_dir_fd, 'POSIX descriptor IO required')
    def test_privacy_changed_during_stream_keeps_bytes_unpublished_and_quota_held(self):
        data = b'private'
        thread_id = self.thread.pk
        class RestrictedStream(io.BytesIO):
            def read(self, size):
                Conversation.objects.filter(pk=thread_id).update(privacy_state='restricted')
                return super().read(size)
        upload = self.reserve(data)
        with self.assertRaises(PermissionDenied):
            self.media.upload(self.context, upload.pk, RestrictedStream(data))
        upload.refresh_from_db()
        upload.attachment.refresh_from_db()
        self.assertEqual(upload.state, 'failed')
        self.assertEqual(upload.attachment.status, 'pending')
        self.assertEqual(upload.attachment.storage_ref, '')
        from identity.models import MediaQuota
        self.assertEqual(MediaQuota.objects.get(workspace=self.workspace).reserved_bytes, len(data))

    def test_legacy_references_require_reconciliation_before_zero_usage_initialization(self):
        Attachment.objects.create(message=self.message, filename='legacy.bin', content_type='application/octet-stream',
                                  storage_ref='legacy-retained', status='ready', size_bytes=20)
        with self.assertRaises(self.media.MediaStorageError):
            self.reserve(b'new')

    def test_backup_freeze_blocks_new_reservation_and_keeps_existing_capacity(self):
        import uuid
        from identity.models import MediaVolume
        first = self.reserve(b'private')
        self.assertTrue(hasattr(MediaVolume, 'maintenance_id'), 'Backup requires a persistent write freeze')
        MediaVolume.objects.filter(pk=1).update(maintenance_id=uuid.uuid4())
        with self.assertRaises(self.media.MediaStorageError):
            self.reserve(b'new', key='frozen')
        first.refresh_from_db()
        self.assertEqual(first.state, 'reserved')
