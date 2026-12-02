"""Durable outbound submission. Network delivery is a separate worker operation."""
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone
from django.utils.module_loading import import_string

from . import api
from .models import AccountBinding, DeliveryAttempt, Message


def active_binding(thread):
    account = thread.account
    if (thread.privacy_state != 'active' or thread.opted_out_at is not None
            or account.state != 'ready' or not account.send_enabled):
        raise PermissionDenied('此会话或账号不能外发。')
    binding = AccountBinding.objects.select_related('connection').filter(
        pk=account.active_binding_id, account=account, retired_at__isnull=True,
        connection__site_id=account.inbox.site_id, connection__enabled=True).first()
    if binding is None:
        raise PermissionDenied('渠道尚未具备外发能力。')
    return binding


def text_parameters(thread, body):
    binding = active_binding(thread)
    policy_path = getattr(settings, 'CONVERSATIONS_OUTBOUND_POLICIES', {}).get(thread.account.channel)
    if not policy_path:
        raise PermissionDenied('渠道尚未具备外发能力。')
    # The policy registry is trusted application configuration, never API input.
    try:
        parameters = import_string(policy_path)(recipient=thread.external_contact_id, body=body,
            last_inbound_at=thread.last_inbound_at, now=timezone.now())
    except ValueError as exc:
        raise ValidationError(str(exc)) from None
    return binding, parameters


def message_parameters(thread, message):
    if message.parameters.get('type') == 'text':
        return text_parameters(thread, message.body)
    validator = getattr(settings, 'CONVERSATIONS_MESSAGE_VALIDATOR', '')
    if not validator:
        raise PermissionDenied('此消息类型尚未安装处理器。')
    return import_string(validator)(thread, message)


def can_reply(thread):
    try:
        text_parameters(thread, 'reply eligibility')
    except (PermissionDenied, ValidationError):
        return False
    return True


def queue_text(context, conversation_id, *, body, expected_revision, idempotency_key):
    api._text(body, 20000)

    def change(actor, thread):
        binding, parameters = text_parameters(thread, body)
        message = Message.objects.create(conversation=thread, binding=binding, author=actor,
            direction='outbound', state='queued', body=body, occurred_at=timezone.now(),
            parameters=parameters, identity_snapshot={
                'account_key': str(thread.account.account_key), 'binding_id': binding.pk,
                'binding_sequence': binding.sequence, 'provider_scope': binding.provider_scope,
                'external_contact_id': thread.external_contact_id})
        DeliveryAttempt.objects.create(message=message, binding=binding)
        # This is queued work, not proof of delivery. Keep reply_due until accepted.
        thread.last_message_at = message.occurred_at
        thread.last_message_preview = body[:200]
        return message

    return api._command(context, conversation_id, 'message.queued', 'conversations.reply',
        expected_revision, idempotency_key, {'body': body}, change)
