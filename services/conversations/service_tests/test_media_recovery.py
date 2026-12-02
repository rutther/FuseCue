"""DB half of Root offline recovery; filesystem evidence is tested on Linux."""
import hashlib
import importlib
from pathlib import Path
import tempfile
import uuid
from unittest.mock import patch

from django.test import TestCase, override_settings
from identity.models import MediaQuota, MediaUpload, MediaVolume, ServiceInstallation
from siteos_conversations import api
from siteos_conversations.models import Attachment, Event
from service_tests.test_workspace import WorkspaceFixture


class MediaRecoveryTests(WorkspaceFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.recovery = importlib.import_module('service.media_recovery')
        self.media = importlib.import_module('service.media')
        directory = tempfile.TemporaryDirectory(); self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name); self.directory.chmod(0o700)
        options = override_settings(MEDIA_ROOT=directory.name, CONVERSATIONS_MEDIA_HEADROOM_BYTES=0,
            CONVERSATIONS_MEDIA_WORKSPACE_QUOTA=64, CONVERSATIONS_MEDIA_FILE_LIMIT=32)
        options.enable(); self.addCleanup(options.disable)
        self.installation = uuid.uuid4(); self.operation = uuid.uuid4()
        ServiceInstallation.objects.create(operation_id=self.installation, instance_id='media-recovery-fixture',
            release_digest='a'*64, fingerprint='b'*64, workspace=self.workspace)
        message = api.add_note(self.context, self.thread.pk, body='Synthetic attachment recovery',
            expected_revision=self.thread.revision, idempotency_key='offline-context')
        self.data = b'original file'
        self.upload = self.media.reserve(self.context, message.pk, key='offline-file', filename='fixture.txt',
            content_type='text/plain', size_bytes=len(self.data), sha256=hashlib.sha256(self.data).hexdigest())
        MediaUpload.objects.filter(pk=self.upload.pk).update(state='writing')
        self.binding = {'instance_id':'media-recovery-fixture', 'installation_id':str(self.installation)}

    def begin(self):
        return self.recovery.begin(self.operation, **self.binding)['uploads'][0]

    def outcome(self, state='ready'):
        if state == 'ready':
            return {'state':state,'upload_id':str(self.upload.pk),'storage_ref':self.upload.pk.hex+'.blob',
                'size_bytes':len(self.data),'sha256':hashlib.sha256(self.data).hexdigest(),
                'device':MediaVolume.objects.get(pk=1).device,'inode':12345}
        return {'state':state,'upload_id':str(self.upload.pk),'storage_ref':'','reservation_bytes':len(self.data)}

    def test_ready_commit_and_lost_reply_replay_charge_once_and_audit_once(self):
        contract = self.begin(); outcome = self.outcome()
        for _ in range(2): self.recovery.apply(self.operation, contract, outcome, **self.binding)
        quota = MediaQuota.objects.get(workspace=self.workspace)
        self.assertEqual((quota.used_bytes, quota.reserved_bytes),(len(self.data),0))
        self.assertEqual(MediaVolume.objects.get(pk=1).reserved_files,0)
        self.assertEqual(Attachment.objects.get(pk=self.upload.attachment_id).status,'ready')
        self.assertEqual(Event.objects.filter(event_type='media.recovered.v1').count(),1)
        self.recovery.finish(self.operation, **self.binding)
        self.assertIsNone(MediaVolume.objects.get(pk=1).maintenance_id)

    def test_partial_is_retained_and_counted_before_releasing_own_fence(self):
        contract = self.begin()
        self.recovery.apply(self.operation, contract, self.outcome('retained_failed'), **self.binding)
        quota = MediaQuota.objects.get(workspace=self.workspace)
        self.assertEqual((quota.used_bytes,quota.reserved_bytes),(0,len(self.data)))
        self.assertEqual(MediaVolume.objects.get(pk=1).reserved_files,1)
        self.assertEqual(MediaUpload.objects.get(pk=self.upload.pk).state,'failed')
        Attachment.objects.filter(pk=self.upload.attachment_id).update(status='ready')
        with self.assertRaises(self.recovery.MediaRecoveryError):
            self.recovery.apply(self.operation,contract,self.outcome('retained_failed'),**self.binding)
        Attachment.objects.filter(pk=self.upload.attachment_id).update(status='pending')
        self.recovery.finish(self.operation, **self.binding)

    def test_foreign_operation_or_installation_cannot_adopt_or_clear_fence(self):
        self.begin()
        for action in (lambda:self.recovery.begin(uuid.uuid4(), **self.binding),
                       lambda:self.recovery.finish(uuid.uuid4(), **self.binding),
                       lambda:self.recovery.begin(self.operation,instance_id='other',installation_id=str(self.installation))):
            with self.assertRaises(self.recovery.MediaRecoveryError): action()
        self.assertEqual(MediaVolume.objects.get(pk=1).maintenance_id,self.operation)
        with self.assertRaises(self.media.MediaStorageError): self.media._locked_volume()
        with self.assertRaises(self.recovery.MediaRecoveryError): self.recovery.finish(self.operation, **self.binding)

    def test_audit_failure_rolls_back_reference_quota_and_original_task_together(self):
        contract = self.begin()
        with patch.object(Event.objects,'create',side_effect=RuntimeError('synthetic audit interruption')):
            with self.assertRaises(RuntimeError): self.recovery.apply(self.operation, contract, self.outcome(), **self.binding)
        self.assertEqual(MediaQuota.objects.get(workspace=self.workspace).reserved_bytes,len(self.data))
        self.assertEqual(MediaUpload.objects.get(pk=self.upload.pk).state,'writing')
        self.assertEqual(Attachment.objects.get(pk=self.upload.attachment_id).status,'pending')
        self.recovery.apply(self.operation,contract,self.outcome(),**self.binding)

    def test_changed_original_contract_or_corrupt_accounting_is_not_guessed(self):
        contract = self.begin(); altered = dict(contract,sha256='f'*64)
        with self.assertRaises(self.recovery.MediaRecoveryError): self.recovery.apply(self.operation,altered,self.outcome(),**self.binding)
        MediaQuota.objects.filter(workspace=self.workspace).update(reserved_bytes=0)
        with self.assertRaises(self.recovery.MediaRecoveryError): self.recovery.apply(self.operation,contract,self.outcome(),**self.binding)
        self.assertEqual(MediaUpload.objects.get(pk=self.upload.pk).state,'writing')

    def test_finish_lost_reply_is_readable_without_reopening_or_clearing_another_fence(self):
        contract=self.begin()
        self.recovery.apply(self.operation,contract,self.outcome('retained_failed'),**self.binding)
        completed=self.recovery.finish(self.operation,**self.binding)
        self.assertEqual(completed['state'],'complete')
        self.assertEqual(self.recovery.finish(self.operation,**self.binding),completed)
        self.assertEqual(Event.objects.filter(event_type='media.recovery.finished.v1').count(),1)
        with self.assertRaises(self.recovery.MediaRecoveryError): self.recovery.begin(self.operation,**self.binding)
        self.assertIsNone(MediaVolume.objects.get(pk=1).maintenance_id)
        next_operation=uuid.uuid4()
        self.recovery.begin(next_operation,**self.binding)
        with self.assertRaises(self.recovery.MediaRecoveryError): self.recovery.finish(self.operation,**self.binding)
        self.assertEqual(MediaVolume.objects.get(pk=1).maintenance_id,next_operation)

    def test_finish_audit_and_fence_commit_together_after_lost_worker(self):
        contract=self.begin()
        self.recovery.apply(self.operation,contract,self.outcome('retained_failed'),**self.binding)
        with patch.object(Event.objects,'create',side_effect=RuntimeError('synthetic final receipt interruption')):
            with self.assertRaises(RuntimeError): self.recovery.finish(self.operation,**self.binding)
        self.assertEqual(MediaVolume.objects.get(pk=1).maintenance_id,self.operation)
        self.assertFalse(Event.objects.filter(event_type='media.recovery.finished.v1').exists())
        self.assertEqual(self.recovery.finish(self.operation,**self.binding)['state'],'complete')

    def test_fence_manifest_accounts_for_all_original_upload_names(self):
        manifest=self.recovery.begin(self.operation,**self.binding)
        self.assertEqual(len(manifest['inventory']),1)
        item=manifest['inventory'][0]
        self.assertEqual((item['upload_id'],item['state'],item['attachment_status']),
                         (str(self.upload.pk),'writing','pending'))
        self.assertEqual(item['storage_ref'],'')
        self.assertEqual(manifest['uploads'][0]['upload_id'],item['upload_id'])

    def test_privacy_retired_or_conflicting_reference_blocks_before_file_recovery(self):
        for status,storage in [('retired',''),('ready',self.upload.pk.hex+'.blob')]:
            with self.subTest(status=status):
                Attachment.objects.filter(pk=self.upload.attachment_id).update(status=status,storage_ref=storage)
                with self.assertRaises(self.recovery.MediaRecoveryError):self.recovery.begin(self.operation,**self.binding)
                self.assertIsNone(MediaVolume.objects.get(pk=1).maintenance_id)
        Attachment.objects.filter(pk=self.upload.attachment_id).update(status='pending',storage_ref='')

    def test_fixed_payload_rejects_extra_actions_and_applies_batch_atomically(self):
        payload=importlib.import_module('tools.service_deployer.media_recovery_payload')
        request={'format':1,'action':'begin','operation':str(self.operation),**self.binding}
        for bad in (dict(request,action='sql'),dict(request,sql='select 1'),dict(request,format=True)):
            with self.assertRaises(ValueError):payload.execute(bad,self.recovery)
        manifest=payload.execute(request,self.recovery)
        contract=manifest['uploads'][0]
        apply=dict(request,action='apply',items=[{'contract':contract,'outcome':self.outcome()},
            {'contract':dict(contract,upload_id=str(uuid.uuid4())),'outcome':self.outcome()}])
        with self.assertRaises(self.recovery.MediaRecoveryError):payload.execute(apply,self.recovery)
        self.assertEqual(MediaUpload.objects.get(pk=self.upload.pk).state,'writing')
        self.assertFalse(Event.objects.filter(event_type='media.recovered.v1').exists())
        apply['items']=apply['items'][:1]
        first=payload.execute(apply,self.recovery)
        self.assertEqual(payload.execute(apply,self.recovery),first)
        self.assertEqual(MediaQuota.objects.get(workspace=self.workspace).used_bytes,len(self.data))
        self.assertEqual(payload.execute(dict(request,action='finish'),self.recovery)['state'],'complete')

    def test_private_payload_receipt_survives_lost_response_without_reopening_fence(self):
        payload=importlib.import_module('tools.service_deployer.media_recovery_payload')
        request={'format':1,'action':'begin','operation':str(self.operation),**self.binding}
        output=self.directory/'private-result';output.mkdir(mode=0o700)
        receipt=output/'result.json'
        first=payload.perform(request,receipt,self.recovery)
        contract=first['result']['uploads'][0]
        self.recovery.apply(self.operation,contract,self.outcome('retained_failed'),**self.binding)
        self.recovery.finish(self.operation,**self.binding)
        # Reading the original durable result must not call begin again.
        self.assertEqual(payload.perform(request,receipt,self.recovery),first)
        self.assertIsNone(MediaVolume.objects.get(pk=1).maintenance_id)
        with self.assertRaises(ValueError):payload.perform(dict(request,operation=str(uuid.uuid4())),receipt,self.recovery)
        import os,stat
        if os.name=='posix':self.assertEqual(stat.S_IMODE(receipt.stat().st_mode),0o400)
