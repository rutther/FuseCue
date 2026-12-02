import importlib
import importlib.util
import json
from pathlib import Path
import tempfile
import uuid

from django.test import TestCase, override_settings
from django.conf import settings
from identity.models import MediaVolume, MediaUpload
from service_tests.test_workspace import WorkspaceFixture


class BackupFreezeTests(WorkspaceFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.assertIsNotNone(importlib.util.find_spec('service.backup'), 'Backup orchestration missing')
        self.backup = importlib.import_module('service.backup')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        Path(self.tmp.name).chmod(0o700)
        self.options = override_settings(MEDIA_ROOT=self.tmp.name)
        self.options.enable(); self.addCleanup(self.options.disable)

    def test_durable_freeze_is_idempotent_and_other_operation_cannot_release_it(self):
        operation = uuid.uuid4()
        self.backup.freeze_media(operation)
        self.backup.freeze_media(operation)
        self.assertEqual(MediaVolume.objects.get().maintenance_id, operation)
        with self.assertRaises(self.backup.BackupError):
            self.backup.unfreeze_media(uuid.uuid4())
        self.backup.unfreeze_media(operation)
        self.assertIsNone(MediaVolume.objects.get().maintenance_id)

    def test_unknown_writer_prevents_snapshot_and_does_not_auto_cancel_it(self):
        from identity.models import MediaQuota
        from siteos_conversations.models import Attachment, Message
        from django.utils import timezone
        message = Message.objects.create(conversation=self.thread, author=self.user, direction='internal',
            state='note', kind='note', occurred_at=timezone.now())
        attachment = Attachment.objects.create(message=message, filename='synthetic', content_type='text/plain')
        MediaUpload.objects.create(workspace=self.workspace, actor=self.user, attachment=attachment,
            key='retained', fingerprint='a'*64, state='writing')
        with self.assertRaises(self.backup.BackupError):
            self.backup.freeze_media(uuid.uuid4())
        self.assertEqual(MediaUpload.objects.get().state, 'writing')

    def test_archive_cannot_be_accepted_when_ready_reference_differs_from_member_digest(self):
        self.assertTrue(hasattr(self.backup, 'verify_reference_manifest'),
                        'Backup must compare DB references with the final encrypted member manifest')
        name = 'a' * 32 + '.blob'
        volume = {'references': [{'storage_ref': name, 'status': 'ready', 'size_bytes': 7, 'sha256': 'b' * 64}]}
        wrong = {'members': [{'name': 'media/' + name, 'size': 7, 'sha256': 'c' * 64}]}
        with self.assertRaises(self.backup.BackupError):
            self.backup.verify_reference_manifest(volume, wrong)
        wrong['members'][0]['sha256'] = 'b' * 64
        self.backup.verify_reference_manifest(volume, wrong)

    def activation_target(self):
        from identity.models import ServiceInstallation
        from tools.service_deployer.state import InstallStore
        from tools.service_deployer.backup_state import MaintenanceStore
        ServiceInstallation.objects.create(operation_id=uuid.uuid4(), instance_id=settings.CONVERSATIONS_INSTANCE_ID,
            release_digest=settings.CONVERSATIONS_RELEASE_DIGEST, fingerprint='a' * 64, workspace=self.workspace)
        root = Path(self.tmp.name) / 'private-control'; root.mkdir(mode=0o700)
        journal = MaintenanceStore(InstallStore(root / 'state'))
        row = journal.create('restore', 'local-activation', {'instance_id': 'synthetic'})
        token = journal.claim(row['id'])
        journal.phase(row['id'], token, 'verified', state='awaiting_activation')
        self.backup.freeze_media(row['id'])
        directory = root / row['id'] / 'extracted'; directory.mkdir(parents=True)
        (directory / 'recovery.json').write_text(json.dumps({'instance_id': settings.CONVERSATIONS_INSTANCE_ID,
            'secret_key': settings.SECRET_KEY, 'oidc_key': settings.OAUTH2_PROVIDER.get('OIDC_RSA_PRIVATE_KEY', ''),
            'health_token': settings.CONVERSATIONS_HEALTH_TOKEN}))
        return journal, row['id']

    def test_active_receiver_cannot_become_an_enabled_restore_copy(self):
        from siteos_conversations.models import ChannelAccount
        journal, operation = self.activation_target()
        ChannelAccount.objects.filter(pk=self.account.pk).update(send_enabled=False, receive_enabled=True)
        with self.assertRaises(self.backup.BackupError):
            self.backup.enable_local_writes(journal, operation)
        self.assertEqual(MediaVolume.objects.get().maintenance_id, uuid.UUID(operation))
        self.assertEqual(journal.get(operation)['state'], 'needs_recovery')

    def test_local_activation_checks_original_epoch_before_unfreezing(self):
        from siteos_conversations.models import ChannelAccount
        from tools.service_deployer.state import InstallConflict
        journal, operation = self.activation_target()
        ChannelAccount.objects.filter(pk=self.account.pk).update(send_enabled=False, receive_enabled=False)
        before = journal.get(operation)
        with self.assertRaises(InstallConflict):
            self.backup.enable_local_writes(journal, operation, expected_epoch=2)
        self.assertEqual(journal.get(operation), before)
        self.assertEqual(MediaVolume.objects.get().maintenance_id, uuid.UUID(operation))
        result = self.backup.enable_local_writes(journal, operation, expected_epoch=1)
        self.assertEqual((result['state'], result['epoch']), ('succeeded', 2))
        self.assertIsNone(MediaVolume.objects.get().maintenance_id)
        self.assertFalse(ChannelAccount.objects.filter(send_enabled=True).exists())
        self.assertFalse(ChannelAccount.objects.filter(receive_enabled=True).exists())

    def test_cli_requires_explicit_original_epoch_and_reports_only_exact_receipt(self):
        import io
        from django.core.management import call_command, CommandError
        from siteos_conversations.models import ChannelAccount
        journal, operation = self.activation_target()
        ChannelAccount.objects.filter(pk=self.account.pk).update(send_enabled=False, receive_enabled=False)
        arguments = ['service_backup', 'enable-local-writes', '--root', str(journal.store.root.parent),
                     '--operation-id', operation]
        before = journal.get(operation)
        for extra in ([], ['--expected-epoch', '2']):
            with self.subTest(extra=extra), self.assertRaises(CommandError):
                call_command(*arguments, *extra, stdout=io.StringIO())
            self.assertEqual(journal.get(operation), before)
            self.assertEqual(MediaVolume.objects.get().maintenance_id, uuid.UUID(operation))
        output = io.StringIO()
        call_command(*arguments, '--expected-epoch', '1', stdout=output)
        result = json.loads(output.getvalue())
        self.assertEqual(set(result), {'id', 'kind', 'state', 'phase', 'epoch', 'updated_at'})
        self.assertEqual((result['id'], result['state'], result['epoch']), (operation, 'succeeded', 2))
