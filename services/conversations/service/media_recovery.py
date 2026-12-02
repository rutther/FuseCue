"""Private DB half of deployment-admin offline attachment recovery.

No HTTP route or automatic worker calls this module. The Root caller must hold
its original maintenance lease, stop the exact managed runtime, prove Linux FD
and mapping quiescence, then reconcile original files before supplying outcomes.
Outcomes here are trusted private IPC, not user-supplied file evidence. Root's
durable journal must retain the original contracts across process interruption.
"""
import hashlib
import json
import uuid

from django.db import transaction
from identity.models import MediaQuota, MediaUpload, MediaVolume, ServiceInstallation
from siteos_conversations.models import Attachment, Event
from . import media


class MediaRecoveryError(RuntimeError):
    pass


def _operation(value):
    try: return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        raise MediaRecoveryError('invalid_recovery_identity') from None


def _completion_key(operation):
    return uuid.uuid5(operation, 'media-recovery-finished')


def _volume(instance_id, installation_id):
    installation = ServiceInstallation.objects.select_for_update().filter(pk=1).first()
    if (installation is None or installation.instance_id != instance_id
            or installation.operation_id != _operation(installation_id)):
        raise MediaRecoveryError('original_installation_changed')
    volume = MediaVolume.objects.select_for_update().filter(pk=1).first()
    if volume is None:
        raise MediaRecoveryError('original_media_volume_missing')
    try: media._match(volume, *media._root_identity())
    except media.MediaStorageError:
        raise MediaRecoveryError('original_media_volume_changed') from None
    return volume


def _fenced(operation, instance_id, installation_id):
    volume = _volume(instance_id, installation_id)
    if volume.maintenance_id != operation:
        raise MediaRecoveryError('original_media_fence_changed')
    return volume


def _usage():
    from .backup import BackupError, _verify_usage
    try: _verify_usage()
    except BackupError:
        raise MediaRecoveryError('original_media_accounting_changed') from None


def _contract(row):
    attachment = row.attachment
    return {'upload_id':str(row.pk), 'workspace_id':row.workspace_id, 'actor_id':row.actor_id,
            'fingerprint':row.fingerprint, 'attachment_id':attachment.pk,
            'message_id':attachment.message_id, 'size_bytes':attachment.size_bytes, 'sha256':attachment.sha256}


def _manifest(operation,volume,instance_id,installation_id):
    rows=list(MediaUpload.objects.select_related('attachment__message__conversation__account__inbox').order_by('pk'))
    recoverable=[];inventory=[]
    for row in rows:
        attachment=row.attachment
        contract=_contract(row)
        if row.state in ('writing','failed'):
            if (attachment.retired_at is not None or attachment.status!='pending' or attachment.storage_ref
                    or row.workspace_id!=attachment.message.conversation.account.inbox.site_id):
                raise MediaRecoveryError('original_attachment_scope_changed')
            recoverable.append(contract)
        inventory.append({**contract,'state':row.state,'attachment_status':attachment.status,
                          'storage_ref':attachment.storage_ref,'retired':attachment.retired_at is not None})
    return {'operation':str(operation),'instance_id':instance_id,'installation_id':str(_operation(installation_id)),
            'volume':{'root_path':volume.root_path,'device':volume.device,'inode':volume.inode},
            'uploads':recoverable,'inventory':inventory}


@transaction.atomic
def begin(operation, *, instance_id, installation_id):
    operation = _operation(operation)
    volume = _volume(instance_id, installation_id)
    if Event.objects.filter(event_key=_completion_key(operation)).exists():
        raise MediaRecoveryError('original_recovery_already_complete')
    if volume.maintenance_id not in (None, operation):
        raise MediaRecoveryError('another_media_maintenance_active')
    _usage()
    result=_manifest(operation,volume,instance_id,installation_id)
    volume.maintenance_id = operation
    volume.save(update_fields=['maintenance_id'])
    return result


@transaction.atomic
def apply(operation, contract, outcome, *, instance_id, installation_id):
    operation = _operation(operation)
    volume = _fenced(operation, instance_id, installation_id)
    if not isinstance(contract, dict) or not isinstance(outcome, dict):
        raise MediaRecoveryError('invalid_recovery_contract')
    try: upload_id = _operation(contract['upload_id'])
    except KeyError: raise MediaRecoveryError('invalid_recovery_contract') from None
    row = MediaUpload.objects.select_for_update(of=('self',)).select_related('attachment__message__conversation__account__inbox').filter(pk=upload_id).first()
    if row is None or _contract(row) != contract:
        raise MediaRecoveryError('original_upload_contract_changed')
    attachment = Attachment.objects.select_for_update().get(pk=row.attachment_id)
    thread = row.attachment.message.conversation
    if attachment.retired_at is not None or row.workspace_id != thread.account.inbox.site_id:
        raise MediaRecoveryError('original_attachment_scope_changed')
    final = upload_id.hex+'.blob'
    state = outcome.get('state')
    if state == 'ready':
        expected = {'state':state,'upload_id':str(upload_id),'storage_ref':final,
                    'size_bytes':attachment.size_bytes,'sha256':attachment.sha256,
                    'device':volume.device,'inode':outcome.get('inode')}
        if type(expected['inode']) is not int or expected['inode'] < 1:
            raise MediaRecoveryError('invalid_ready_file_evidence')
    elif state == 'retained_failed':
        expected = {'state':state,'upload_id':str(upload_id),'storage_ref':'',
                    'reservation_bytes':attachment.size_bytes}
    else:
        raise MediaRecoveryError('invalid_recovery_outcome')
    if outcome != expected:
        raise MediaRecoveryError('original_file_evidence_changed')
    event_key = uuid.uuid5(operation, 'media-recovery:'+str(upload_id))
    payload = {'operation':str(operation),'contract':contract,'outcome':outcome}
    previous = Event.objects.filter(event_key=event_key).first()
    if previous is not None:
        if (previous.event_type != 'media.recovered.v1' or previous.payload != payload
                or previous.conversation_id != thread.pk or previous.site_id != row.workspace_id
                or row.state != ('ready' if state == 'ready' else 'failed')
                or (attachment.status,attachment.storage_ref) != (
                    ('ready',final) if state == 'ready' else ('pending',''))):
            raise MediaRecoveryError('original_recovery_receipt_changed')
        _usage()
        return payload
    if row.state not in ('writing','failed') or attachment.status != 'pending' or attachment.storage_ref:
        raise MediaRecoveryError('original_upload_requires_inspection')
    quota = MediaQuota.objects.select_for_update().get(workspace_id=row.workspace_id)
    _usage()
    if state == 'ready':
        if quota.reserved_bytes < attachment.size_bytes or volume.reserved_bytes < attachment.size_bytes or volume.reserved_files < 1:
            raise MediaRecoveryError('original_reservation_missing')
        attachment.status, attachment.storage_ref = 'ready', final
        attachment.save(update_fields=['status','storage_ref'])
        row.state, row.failure_code = 'ready', ''
        quota.reserved_bytes -= attachment.size_bytes
        quota.used_bytes += attachment.size_bytes
        volume.reserved_bytes -= attachment.size_bytes
        volume.reserved_files -= 1
        quota.save(update_fields=['reserved_bytes','used_bytes'])
        volume.save(update_fields=['reserved_bytes','reserved_files'])
    else:
        row.state = 'failed'
        if not row.failure_code: row.failure_code = 'offline_partial_retained'
    row.save(update_fields=['state','failure_code','updated_at'])
    Event.objects.create(event_key=event_key,site_id=row.workspace_id,conversation_id=thread.pk,
                         event_type='media.recovered.v1',payload=payload)
    _usage()
    return payload


@transaction.atomic
def finish(operation, *, instance_id, installation_id):
    operation = _operation(operation)
    volume = _volume(instance_id, installation_id)
    installation = ServiceInstallation.objects.get(pk=1)
    receipt_keys = sorted(str(value) for value in Event.objects.filter(
        event_type='media.recovered.v1',payload__operation=str(operation)).values_list('event_key',flat=True))
    # An opaque digest binds all original upload results without publishing
    # another workspace's attachment or event identities to the install site.
    payload = {'operation':str(operation),'state':'complete','instance_id':instance_id,
        'installation_id':str(_operation(installation_id)),
        'volume_identity':{'device':str(volume.device),'inode':str(volume.inode)},
        'receipt_digest':hashlib.sha256(json.dumps(receipt_keys,separators=(',',':')).encode()).hexdigest()}
    previous = Event.objects.filter(event_key=_completion_key(operation)).first()
    if previous is not None:
        if (previous.event_type != 'media.recovery.finished.v1' or previous.payload != payload
                or previous.site_id != installation.workspace_id or previous.conversation_id is not None
                or volume.maintenance_id is not None):
            raise MediaRecoveryError('original_finish_receipt_or_fence_changed')
        return payload
    if volume.maintenance_id != operation:
        raise MediaRecoveryError('original_media_fence_changed')
    if MediaUpload.objects.filter(state='writing').exists():
        raise MediaRecoveryError('original_writers_unreconciled')
    _usage()
    Event.objects.create(event_key=_completion_key(operation),site_id=installation.workspace_id,
                         event_type='media.recovery.finished.v1',payload=payload)
    volume.maintenance_id = None
    volume.save(update_fields=['maintenance_id'])
    return payload
