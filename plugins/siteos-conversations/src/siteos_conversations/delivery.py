"""One durable attempt, no automatic replay of a possibly completed send.

Call only from an owned worker, outside any caller transaction. A separate
committed claim precedes IO. The second guarded transaction holds the account
and business admission while dispatching; a crash leaves the original claim.
"""
from datetime import timedelta
import uuid
from django.core.exceptions import PermissionDenied, ValidationError
from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone
from django.utils.module_loading import import_string
from . import api, outbound
from .admission import admitted
from .models import ChannelAccount, Conversation, DeliveryAttempt


class DeliveryRejected(Exception):
    """Trusted adapter confirms no accepted message; never for transport timeout."""


def _locked(site_id, attempt_id):
    ref = DeliveryAttempt.objects.filter(pk=attempt_id,
        message__conversation__account__inbox__site_id=site_id).values(
        'message__conversation_id', 'message__conversation__account_id').first()
    if ref is None:
        raise PermissionDenied('发送任务不在当前工作区。')
    ChannelAccount.objects.select_for_update().get(pk=ref['message__conversation__account_id'])
    thread = Conversation.objects.select_for_update().get(pk=ref['message__conversation_id'])
    attempt = DeliveryAttempt.objects.select_for_update().select_related('message').get(pk=attempt_id)
    return attempt, thread


def _save(attempt, thread, status, state, code='', external_id=''):
    attempt.status = status
    attempt.error_code = code
    attempt.external_message_id = external_id
    attempt.save(update_fields=['status', 'error_code', 'external_message_id', 'updated_at'])
    attempt.message.state = state
    attempt.message.save(update_fields=['state'])
    if status == 'accepted' and (thread.last_inbound_at is None
            or thread.last_inbound_at <= attempt.message.occurred_at):
        thread.reply_due = False
    thread.revision += 1
    thread.save(update_fields=['reply_due', 'revision', 'updated_at'])
    api._event(thread, 'message.delivery_changed', message_id=attempt.message_id)
    return status


def _ready(attempt, thread):
    authorizer = getattr(settings, 'CONVERSATIONS_DELIVERY_AUTHORIZER', None)
    if not authorizer:
        raise PermissionDenied('发送权限校验尚未配置。')
    import_string(authorizer)(attempt.message)
    binding, parameters = outbound.message_parameters(thread, attempt.message)
    if (binding.pk != attempt.binding_id or binding.pk != attempt.message.binding_id
            or parameters != attempt.message.parameters or not attempt.message.author_id
            or not attempt.message.author.is_active or not attempt.message.author.is_staff):
        raise PermissionDenied('发送来源或账号状态已改变。')
    return binding, parameters


@admitted('send')
@transaction.atomic
def _claim(site_id, attempt_id):
    attempt, thread = _locked(site_id, attempt_id)
    if attempt.status != 'queued':
        return attempt.status, None
    try:
        _ready(attempt, thread)
    except (PermissionDenied, ValidationError):
        return _save(attempt, thread, 'cancelled', 'cancelled', 'send_not_allowed'), None
    token = uuid.uuid4()
    attempt.claim_token = token
    attempt.lease_expires_at = timezone.now() + timedelta(minutes=2)
    attempt.status = 'claimed'
    attempt.save(update_fields=['claim_token', 'lease_expires_at', 'status', 'updated_at'])
    attempt.message.state = 'sending'
    attempt.message.save(update_fields=['state'])
    return 'claimed', token


@admitted('send')
@transaction.atomic
def _perform(site_id, attempt_id, token, transport):
    attempt, thread = _locked(site_id, attempt_id)
    if attempt.status != 'claimed' or attempt.claim_token != token:
        return attempt.status
    if attempt.lease_expires_at is None or attempt.lease_expires_at <= timezone.now():
        return _save(attempt, thread, 'unknown', 'unknown', 'delivery_claim_expired')
    try:
        binding, payload = _ready(attempt, thread)
    except (PermissionDenied, ValidationError):
        return _save(attempt, thread, 'cancelled', 'cancelled', 'send_not_allowed')
    try:
        # A committed claim nonce lets an authenticated provider callback prove
        # the original attempt even when its HTTP response never reaches us.
        payload={**payload,'_siteos_delivery_reference':'cv1:'+str(attempt.message.message_key)
                 +':'+str(attempt.epoch)+':'+attempt.claim_token.hex}
        result = transport(binding, payload, str(attempt.message.message_key))
        external_id = result.external_message_id
        if not isinstance(external_id, str) or not external_id.strip() or len(external_id) > 255:
            raise ValueError('Unconfirmed provider result')
    except DeliveryRejected:
        return _save(attempt, thread, 'rejected', 'failed', 'provider_rejected')
    except Exception:
        return _save(attempt, thread, 'unknown', 'unknown', 'delivery_result_unknown')
    return _save(attempt, thread, 'accepted', 'sent', external_id=external_id)


@admitted('write')
@transaction.atomic
def _unknown(site_id, attempt_id, token):
    # A DB/guard failure after the durable claim does not authorize another send.
    attempt, thread = _locked(site_id, attempt_id)
    if attempt.status == 'claimed' and attempt.claim_token == token:
        return _save(attempt, thread, 'unknown', 'unknown', 'delivery_result_unknown')
    return attempt.status


@admitted('write')
@transaction.atomic
def reconcile_claim(site_id, attempt_id):
    """An abandoned claim is uncertain, never permission to resend.

    Locks serialize with the running transport transaction. If that transaction
    finishes successfully before this lock is acquired its result is preserved.
    """
    attempt, thread = _locked(site_id, attempt_id)
    if attempt.status == 'claimed' and (attempt.lease_expires_at is None
            or attempt.lease_expires_at <= timezone.now()):
        return _save(attempt, thread, 'unknown', 'unknown', 'delivery_claim_expired')
    return attempt.status


def deliver_one(site_id, attempt_id, transport):
    if connection.in_atomic_block:
        raise RuntimeError('Delivery requires a committed claim outside caller transactions.')
    if not callable(transport):
        raise TypeError('Trusted transport required')
    state, token = _claim(site_id, attempt_id)
    if token is None:
        return state
    try:
        return _perform(site_id, attempt_id, token, transport)
    except Exception:
        return _unknown(site_id, attempt_id, token)
