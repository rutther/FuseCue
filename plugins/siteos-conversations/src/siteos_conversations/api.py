"""Versioned conversation commands; no concrete channel or CRM dependencies.

HTTP callers enter through the host SDK's enabled-site execution fence. Workers
must obtain that same fence before invoking these commands. No command performs
network IO. Receipts and domain events commit with their corresponding changes.
"""
from datetime import UTC
import hashlib
import json
import uuid

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import (AccountBinding, ChannelAccount, CommandReceipt, ContactIdentity,
                     Conversation, Event, InboxMember, InboundReceipt, Message)
from .admission import admitted


class CommandConflict(Exception):
    """The expected state or an existing idempotency payload does not match."""


def commands():
    """Side-effect-free capability discovery; consumers use named v1 commands."""
    from types import MappingProxyType
    return MappingProxyType({'ingest_message': ingest_message, 'visible_conversations': visible_conversations,
                             'add_note': add_note, 'claim': claim, 'mark_read': mark_read, 'set_status': set_status})


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _text(value, limit, *, empty=False):
    if not isinstance(value, str) or len(value) > limit or ('\x00' in value) or (not empty and not value.strip()):
        raise ValidationError('内容为空或超出允许长度。')
    return value


def _actor(context, permission):
    if callable(getattr(context, 'authorize', None)):
        context.authorize(permission)
    actor = get_user_model().objects.filter(pk=context.actor.pk, is_active=True, is_staff=True).first()
    if actor is None or permission not in context.permissions:
        raise PermissionDenied('没有会话操作权限。')
    return actor


def visible_conversations(context):
    actor = _actor(context, 'conversations.read')
    queryset = Conversation.objects.filter(account__inbox__site_id=context.site.pk,
                                           account__inbox__enabled=True).exclude(privacy_state='erased')
    allowed = context.allowed_inbox_ids() if callable(getattr(context, 'allowed_inbox_ids', None)) else None
    if allowed is not None:
        queryset = queryset.filter(account__inbox_id__in=allowed)
    if actor.is_superuser or 'conversations.admin' in context.permissions:
        return queryset
    memberships = InboxMember.objects.filter(user=actor, enabled=True, inbox__enabled=True,
                                             inbox__site_id=context.site.pk)
    return queryset.filter(Q(account__inbox_id__in=memberships.filter(role='manager').values('inbox_id')) |
                           (Q(account__inbox_id__in=memberships.values('inbox_id')) &
                            (Q(owner_id=actor.pk) | Q(owner__isnull=True))))


def _locked_thread(context, conversation_id, permission):
    actor = _actor(context, permission)
    if callable(getattr(context, 'authorize_write', None)):
        context.authorize_write()
    # All writers lock account before thread, including the inbound receiver.
    account_id = Conversation.objects.filter(pk=conversation_id,
                  account__inbox__site_id=context.site.pk).values_list('account_id', flat=True).first()
    if account_id is None:
        raise PermissionDenied('无法访问此会话。')
    ChannelAccount.objects.select_for_update().get(pk=account_id)
    thread = visible_conversations(context).select_for_update(of=('self',)).filter(pk=conversation_id).first()
    if thread is None or thread.privacy_state != 'active':
        raise PermissionDenied('无法操作此会话。')
    membership = InboxMember.objects.filter(inbox_id=thread.account.inbox_id, user=actor, enabled=True).first()
    if (not actor.is_superuser and 'conversations.admin' not in context.permissions
            and (membership is None or membership.role not in ('agent', 'manager'))):
        raise PermissionDenied('当前收件范围仅允许查看。')
    return actor, thread


def _event(thread, event_type, **payload):
    return Event.objects.create(site_id=thread.account.inbox.site_id, conversation=thread,
                                event_type=event_type,
                                payload={'conversation_id': thread.pk, 'account_id': thread.account_id,
                                         'revision': thread.revision, **payload})


@admitted('write')
def _command(context, conversation_id, name, permission, expected_revision, idempotency_key, payload, change):
    _text(idempotency_key, 100)
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValidationError('缺少有效的会话版本。')
    fingerprint = _digest({'command': name, 'revision': expected_revision, 'payload': payload})
    with transaction.atomic():
        actor, thread = _locked_thread(context, conversation_id, permission)
        receipt = CommandReceipt.objects.filter(conversation=thread, actor=actor, key=idempotency_key).first()
        if receipt:
            if receipt.command != name or receipt.payload_sha256 != fingerprint:
                raise CommandConflict('同一操作标识对应了不同内容。')
            if 'message_id' in receipt.result:
                return Message.objects.get(pk=receipt.result['message_id'], conversation=thread)
            return thread
        if thread.revision != expected_revision:
            raise CommandConflict('会话已更新，请刷新后重试。')
        result = change(actor, thread)
        thread.revision += 1
        thread.save()
        result_data = {'message_id': result.pk} if isinstance(result, Message) else {'conversation_id': thread.pk}
        CommandReceipt.objects.create(conversation=thread, actor=actor, key=idempotency_key, command=name,
                                      payload_sha256=fingerprint, result=result_data)
        _event(thread, name, actor_id=actor.pk, **result_data)
        return result


def add_note(context, conversation_id, *, body, expected_revision, idempotency_key):
    _text(body, 20000)

    def change(actor, thread):
        return Message.objects.create(conversation=thread, author=actor, direction='internal', kind='note',
                                      state='note', body=body, occurred_at=timezone.now())
    return _command(context, conversation_id, 'conversation.note_added', 'conversations.reply',
                    expected_revision, idempotency_key, {'body': body}, change)


def claim(context, conversation_id, *, expected_revision, idempotency_key):
    def change(actor, thread):
        thread.owner = actor
        return thread
    return _command(context, conversation_id, 'conversation.claimed', 'conversations.assign',
                    expected_revision, idempotency_key, {}, change)


def mark_read(context, conversation_id, *, expected_revision, idempotency_key):
    def change(actor, thread):
        thread.unread_count = 0
        return thread
    return _command(context, conversation_id, 'conversation.read', 'conversations.read',
                    expected_revision, idempotency_key, {}, change)


def set_status(context, conversation_id, *, status, expected_revision, idempotency_key):
    if status not in ('open', 'closed'):
        raise ValidationError('会话状态无效。')

    def change(actor, thread):
        thread.status = status
        return thread
    return _command(context, conversation_id, 'conversation.status_changed', 'conversations.reply',
                    expected_revision, idempotency_key, {'status': status}, change)


@admitted('receive')
@transaction.atomic
def ingest_message(*, site_id, account_id, binding_id, external_event_id, external_contact_id,
                   display_name, body, occurred_at, history=False):
    """Called by a verified, account-scoped adapter after provider authentication.

Historical import is explicitly separate from realtime inbound work. Neither a
new sales lead nor a customer service window is inferred from a history record.
"""
    for value, limit in ((external_event_id, 255), (external_contact_id, 255)):
        _text(value, limit)
    _text(display_name, 200, empty=True)
    _text(body, 20000, empty=True)
    if type(history) is not bool or not hasattr(occurred_at, 'tzinfo') or timezone.is_naive(occurred_at):
        raise ValidationError('消息时间必须包含时区。')
    account = ChannelAccount.objects.select_for_update().filter(pk=account_id, inbox__site_id=site_id,
                                                                 inbox__enabled=True).first()
    if account is None:
        raise PermissionDenied('账号不属于此站点。')
    binding = AccountBinding.objects.select_related('connection').filter(pk=binding_id, account=account,
                                                                         connection__site_id=site_id).first()
    if (binding is None or binding.retired_at is not None or account.active_binding_id != binding.pk
            or account.state != 'ready' or not account.receive_enabled or not binding.connection.enabled):
        raise PermissionDenied('账号接收未就绪。')
    kind = 'history.message' if history else 'message'
    fingerprint = _digest({'contact_id': external_contact_id, 'display_name': display_name, 'body': body,
                           'occurred_at': occurred_at.astimezone(UTC).isoformat(), 'history': history})
    receipts = InboundReceipt.objects.filter(binding=binding, external_event_id=external_event_id)
    receipt = receipts.filter(kind=kind).first()
    if receipt:
        existing = _received_message(receipt, account)
        _same_inbound_content(existing, external_contact_id, body, occurred_at)
        return existing
    # History and live delivery have separate receipts, but one provider message
    # identity within a binding. The existing account lock serializes both paths.
    counterpart = receipts.filter(kind='message' if history else 'history.message').first()
    existing = None
    if counterpart:
        existing = _received_message(counterpart, account)
        _same_inbound_content(existing, external_contact_id, body, occurred_at)
    thread, _ = Conversation.objects.select_for_update().get_or_create(account=account,
                   external_contact_id=external_contact_id, defaults={'display_name': display_name})
    if thread.privacy_state != 'active':
        raise PermissionDenied('此会话受隐私限制，不能恢复消息内容。')
    receipt = InboundReceipt.objects.create(binding=binding, external_event_id=external_event_id,
                                           kind=kind, source_sha256=fingerprint)
    message = existing or Message.objects.create(conversation=thread, binding=binding, inbound_receipt=receipt,
                direction='inbound', state='received', body=body, occurred_at=occurred_at,
                identity_snapshot={'account_key': str(account.account_key), 'binding_id': binding.pk,
                                   'binding_sequence': binding.sequence, 'provider_scope': binding.provider_scope,
                                   'external_contact_id': external_contact_id})
    ContactIdentity.objects.get_or_create(account=account, kind='external', value=external_contact_id,
                       valid_until=None, defaults={'conversation': thread, 'valid_from': occurred_at})
    if not history:
        thread.unread_count += 1
        thread.reply_due = True
        thread.status = 'open'
        if thread.last_inbound_at is None or occurred_at > thread.last_inbound_at:
            thread.last_inbound_at = occurred_at
    if not existing and (thread.last_message_at is None or occurred_at >= thread.last_message_at):
        thread.last_message_at = occurred_at
        thread.last_message_preview = body[:200]
    if not existing or not history:
        thread.revision += 1
        thread.save()
        _event(thread, 'message.imported' if history else 'message.received', message_id=message.pk)
    receipt.processed_at = timezone.now()
    receipt.result_key = str(message.message_key)
    receipt.save(update_fields=['processed_at', 'result_key'])
    return message


def _same_inbound_content(message, contact_id, body, occurred_at):
    # Profile/display names may change between deliveries. The immutable message
    # content, provider contact and instant must still match; keep original hashes.
    if (message.conversation.external_contact_id != contact_id or message.body != body
            or message.occurred_at != occurred_at):
        raise CommandConflict('相同平台消息包含不同内容。')


def _received_message(receipt, account):
    """Resolve an original or secondary receipt without crossing an identity scope."""
    lookup = Q(inbound_receipt=receipt)
    if receipt.result_key:
        try:
            lookup |= Q(message_key=uuid.UUID(receipt.result_key))
        except (ValueError, TypeError, AttributeError):
            raise CommandConflict('消息收据需要核对。') from None
    values = list(Message.objects.filter(lookup, binding_id=receipt.binding_id,
        conversation__account=account, direction='inbound').select_related('conversation')[:2])
    if len(values) != 1 or (receipt.result_key and str(values[0].message_key) != receipt.result_key):
        raise CommandConflict('消息收据需要核对。')
    message = values[0]
    if message.conversation.privacy_state != 'active':
        raise PermissionDenied('此会话受隐私限制，不能恢复消息内容。')
    return message
