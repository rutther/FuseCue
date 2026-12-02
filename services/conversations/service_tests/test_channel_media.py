"""Run on the Linux distribution test host: actual private bytes and PostgreSQL."""
import hashlib
from io import BytesIO
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings
from service_tests.test_workspace import WorkspaceFixture
from siteos_conversations.models import Attachment, Conversation


class ChannelMediaTests(WorkspaceFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        Path(self.directory.name).chmod(0o700)
        options = override_settings(MEDIA_ROOT=self.directory.name, CONVERSATIONS_MEDIA_HEADROOM_BYTES=0,
            CONVERSATIONS_MEDIA_WORKSPACE_QUOTA=1024, CONVERSATIONS_MEDIA_FILE_LIMIT=64)
        options.enable()
        self.addCleanup(options.disable)
        guard = patch('service.business_admission.admission_state', return_value=True)
        guard.start()
        self.addCleanup(guard.stop)
        self.message = self.thread.messages.first()
        self.message.kind = 'document'
        self.message.save()
        self.attachment = Attachment.objects.create(message=self.message, external_media_id='media-one',
            filename='example.pdf', content_type='application/pdf')

    def test_received_media_is_encrypted_referenced_private_and_not_fetched_twice(self):
        from service.channel_media import remember, fetch_attachment
        from service.media import open_attachment
        from identity.models import ChannelMediaReference, MediaQuota
        data = b'%PDF-synthetic-document'
        remember(self.attachment, {'link': 'https://api.ycloud.com/v2/whatsapp/media/download/1?sig=synthetic-private'})
        self.assertNotIn(b'synthetic-private', bytes(ChannelMediaReference.objects.get().sealed))
        with patch('service.channel_media.retrieve', return_value=(data, 'application/pdf')) as transport:
            ready = fetch_attachment(self.context, self.attachment.pk)
            again = fetch_attachment(self.context, self.attachment.pk)
        self.assertEqual(transport.call_count, 1)
        self.assertEqual(ready.pk, again.pk)
        with open_attachment(self.context, ready.pk) as stream:
            self.assertEqual(stream.read(), data)
        quota = MediaQuota.objects.get(workspace=self.workspace)
        self.assertEqual((quota.used_bytes, quota.reserved_bytes), (len(data), 0))

    def test_privacy_change_during_network_prevents_storing_and_serving(self):
        from service.channel_media import remember, fetch_attachment
        remember(self.attachment, {})
        def retrieve(*args, **kwargs):
            Conversation.objects.filter(pk=self.thread.pk).update(privacy_state='restricted')
            return b'%PDF-synthetic', 'application/pdf'
        with patch('service.channel_media.retrieve', side_effect=retrieve), self.assertRaises(PermissionDenied):
            fetch_attachment(self.context, self.attachment.pk)
        self.assertFalse(list(Path(self.directory.name).iterdir()))

    def test_public_upload_api_cannot_replace_received_attachment(self):
        from service.media import reserve
        with self.assertRaises(PermissionDenied):
            reserve(self.context, self.message.pk, key='not-a-note', filename='x.pdf', content_type='application/pdf',
                size_bytes=1, sha256=hashlib.sha256(b'x').hexdigest())
