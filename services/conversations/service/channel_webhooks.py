"""Authenticated, durable channel inbox. Provider retries never execute a send."""
from datetime import datetime, timezone as dt_timezone
import hashlib
import hmac
import json
import uuid
from cryptography.fernet import InvalidToken
from django.core.exceptions import PermissionDenied, ValidationError, RequestDataTooBig
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods
from identity.models import ChannelWebhookReceipt
from siteos_conversations import api
from siteos_conversations.admission import admitted
from siteos_conversations.models import AccountBinding, ChannelAccount, Conversation, DeliveryAttempt, Attachment, Event
from siteos_whatsapp.types import InboundEventError, ProviderAccount
from siteos_whatsapp.webhooks import MAX_WEBHOOK_BYTES, parse_meta_body, parse_ycloud_body
from .channel_credentials import resolve, _cipher
from .business_admission import MaintenanceUnavailable, unavailable


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


@admitted('receive')
@transaction.atomic
def _enqueue(binding, events):
    account = ChannelAccount.objects.select_for_update().get(pk=binding.account_id)
    count = 0
    for event in events:
        data = _encoded(event)
        digest = hashlib.sha256(data).hexdigest()
        if ChannelWebhookReceipt.objects.filter(binding=binding, digest=digest).exists():
            continue
        key = uuid.uuid4()
        contact = event.get('wa_id') or (event.get('status') or {}).get('recipient_id')
        private = isinstance(contact, str) and Conversation.objects.filter(account=account,
            external_contact_id__in=(contact, contact.lstrip('+'))).exclude(privacy_state='active').exists()
        if not private and event.get('event_type') == 'contact_preference' and event.get('preference') == 'stop':
            # Opt-out is effective at authenticated receipt, before any worker
            # can claim another send. Resume is processed in the durable queue.
            _preference(binding, event)
        row = ChannelWebhookReceipt(key=key, binding=binding, digest=digest,
            kind=event.get('event_type', 'unsupported')[:40], state='suppressed' if private else 'pending')
        row.sealed = b'' if private else _cipher().encrypt(_encoded({'key': str(key),
            'binding': binding.pk, 'digest': digest, 'event': event}))
        row.save(force_insert=True)
        count += 1
    return count


@csrf_exempt
@require_http_methods(['GET', 'POST'])
def webhook(request, account_key, binding_id):
    binding = AccountBinding.objects.select_related('account__inbox__site', 'connection').filter(
        pk=binding_id, account__account_key=account_key, account__channel='whatsapp',
        account__inbox__site__enabled=True).first()
    if binding is None or binding.connection.site_id != binding.account.inbox.site_id:
        return HttpResponse(status=404)
    try:
        secrets = resolve(binding.account.inbox.site_id, binding.connection.provider, binding.credential_ref)
        if request.method == 'GET':
            challenge = request.GET.get('hub.challenge', '')
            if (binding.connection.provider != 'meta' or request.GET.get('hub.mode') != 'subscribe'
                    or not challenge or len(challenge) > 2000
                    or not hmac.compare_digest(request.GET.get('hub.verify_token', ''), secrets['verify_token'])):
                return HttpResponse(status=403)
            return HttpResponse(challenge, content_type='text/plain')
        try:
            if int(request.META.get('CONTENT_LENGTH') or 0) > MAX_WEBHOOK_BYTES:
                return HttpResponse(status=413)
            raw = request.body
        except (ValueError, RequestDataTooBig):
            return HttpResponse(status=413)
        if len(raw) > MAX_WEBHOOK_BYTES:
            return HttpResponse(status=413)
        if binding.connection.provider == 'meta':
            events = parse_meta_body(raw, request.headers.get('X-Hub-Signature-256', ''), secrets['app_secret'])
            if any(event.get('phone_number_id') != binding.provider_scope for event in events):
                return HttpResponse(status=403)
        elif binding.connection.provider == 'ycloud':
            account = ProviderAccount(binding.provider_scope, {**binding.configuration,
                'transport_provider': 'ycloud', 'business_phone_e164': binding.provider_scope})
            events = parse_ycloud_body(raw, request.headers.get('YCloud-Signature', ''),
                secrets['webhook_secret'], account=account)
        else:
            return HttpResponse(status=404)
        if not events or len(events) > 1000:
            return JsonResponse({'error': 'unsupported_or_empty_envelope'}, status=422)
        count = _enqueue(binding, events)
        return JsonResponse({'accepted': True, 'new_events': count})
    except MaintenanceUnavailable:
        return unavailable()
    except (PermissionDenied, InboundEventError, ValidationError, KeyError, ValueError, TypeError):
        return JsonResponse({'error': 'webhook_not_accepted'}, status=403)


def _time(value):
    try:
        if isinstance(value, str) and value.isdigit():
            return datetime.fromtimestamp(int(value), tz=dt_timezone.utc)
        at = parse_datetime(value) if isinstance(value, str) else None
        if at is None or timezone.is_naive(at):
            raise ValueError
        return at
    except (ValueError, OverflowError, OSError):
        raise ValidationError('消息时间无效。') from None


def _message(binding, event):
    raw = event['message']
    kind = raw.get('type', 'unknown')
    if kind == 'text':
        body = raw['text']['body']
    elif kind in ('image', 'video', 'audio', 'document', 'sticker'):
        media = raw.get(kind) or {}
        if not isinstance(media.get('id'), str) or not 1 <= len(media['id']) <= 255:
            raise ValidationError('媒体标识需要核对。')
        body = media.get('caption') or {'image':'[图片]', 'video':'[视频]', 'audio':'[语音]',
                                      'document':'[文件]', 'sticker':'[贴纸]'}[kind]
    else:
        raise ValidationError('此消息类型需要核对。')
    if event['event_type'] == 'history' and event.get('history_direction') != 'inbound':
        raise ValidationError('历史出站消息需要核对。')
    message = api.ingest_message(site_id=binding.account.inbox.site_id, account_id=binding.account_id,
        binding_id=binding.pk, external_event_id=event['message_id'], external_contact_id=event['wa_id'],
        display_name=((event.get('contact') or {}).get('profile') or {}).get('name', ''),
        body=body, occurred_at=_time(raw.get('timestamp')), history=event['event_type'] == 'history')
    if message.kind != kind:
        message.kind = kind
        message.save(update_fields=['kind'])
    if kind != 'text':
        attachment, _ = Attachment.objects.get_or_create(message=message, external_media_id=media['id'], defaults={
            'filename': str(media.get('filename') or kind)[:255],
            'content_type': str(media.get('mime_type') or 'application/octet-stream')[:120]})
        from .channel_media import remember
        remember(attachment, media)


def _preference(binding, event):
    state, contact = event.get('preference'), event.get('wa_id')
    if state not in ('stop', 'resume'):
        raise ValidationError('偏好状态无效。')
    api._text(contact, 255)
    raw = event.get('preference_timestamp')
    if raw is None:
        if state != 'stop':
            raise ValidationError('缺少恢复联系的时间。')
        at = timezone.now()
    elif event.get('preference_timestamp_unit') == 'milliseconds':
        try:
            at = datetime.fromtimestamp(int(raw) / 1000, tz=dt_timezone.utc)
        except (ValueError, TypeError, OverflowError, OSError):
            raise ValidationError('偏好时间无效。') from None
    else:
        at = _time(raw)
    thread = Conversation.objects.select_for_update().filter(account_id=binding.account_id,
                                                             external_contact_id=contact).first()
    if thread is None:
        if state == 'resume':
            return
        thread = Conversation.objects.create(account_id=binding.account_id, external_contact_id=contact)
    if thread.privacy_state != 'active':
        return
    previous = (thread.metadata or {}).get('channel_preference', {})
    if previous.get('at') and (_time(previous['at']) >= at or (raw is None and previous.get('state') == 'stop')):
        return
    # A provider resume never clears an independent/manual privacy restriction.
    if state == 'resume' and thread.opted_out_at and not previous:
        return
    thread.metadata = {**(thread.metadata or {}), 'channel_preference': {'at': at.isoformat(), 'state': state}}
    thread.opted_out_at = at if state == 'stop' else None
    thread.revision += 1
    thread.save(update_fields=['metadata', 'opted_out_at', 'revision', 'updated_at'])
    api._event(thread, 'conversation.contact_preference_changed', preference=state)


def _status(binding, event, *, allow_unknown=False):
    status = event['delivery_status']
    if status not in ('sent', 'delivered', 'read', 'failed'):
        raise ValidationError('此状态需要核对。')
    from .delivery_recovery import _attempt
    attempt = _attempt(binding,event)
    recipient = str((event.get('status') or {}).get('recipient_id') or '').lstrip('+')
    if not recipient or recipient != attempt.message.conversation.external_contact_id.lstrip('+'):
        raise ValidationError('状态回执的客户身份不符。')
    thread = Conversation.objects.select_for_update().get(pk=attempt.message.conversation_id)
    attempt = DeliveryAttempt.objects.select_for_update().select_related('message').get(pk=attempt.pk)
    if thread.privacy_state != 'active':
        raise PermissionDenied('此会话受隐私限制。')
    message = attempt.message
    if attempt.status in ('unknown','claimed'):
        if not allow_unknown:raise ValidationError('结果未知的原尝试需要管理员核对平台证据。')
        if message.state=='cancelled':raise ValidationError('原消息已取消。')
        attempt.status='accepted';attempt.external_message_id=event['message_id'];attempt.error_code=''
        attempt.save(update_fields=['status','external_message_id','error_code','updated_at'])
    order = {'queued': 0, 'sending': 0, 'unknown': 0, 'sent': 1, 'delivered': 2, 'read': 3}
    if message.state == 'cancelled' or message.state == status:
        return
    if status == 'failed':
        if message.state in ('delivered', 'read'):
            return
    elif message.state == 'failed' and status == 'sent':
        return
    elif order.get(message.state, 0) >= order.get(status, 0):
        return
    message.state = status
    message.save(update_fields=['state'])
    thread.revision += 1
    thread.save(update_fields=['revision', 'updated_at'])
    api._event(thread, 'message.delivery_changed', message_id=message.pk)


@admitted('receive')
@transaction.atomic
def process_one(key):
    ref = ChannelWebhookReceipt.objects.select_related('binding__account__inbox__site', 'binding__connection').get(pk=key)
    account = ChannelAccount.objects.select_for_update().get(pk=ref.binding.account_id)
    row = ChannelWebhookReceipt.objects.select_for_update().get(pk=key)
    if row.state != 'pending':
        return row.state
    if row.kind != 'status' and (not account.receive_enabled or not ref.binding.connection.enabled):
        return 'pending'
    try:
        envelope = json.loads(_cipher().decrypt(bytes(row.sealed)))
        if (envelope['key'] != str(row.key) or envelope['binding'] != row.binding_id
                or envelope['digest'] != row.digest or hashlib.sha256(_encoded(envelope['event'])).hexdigest() != row.digest):
            raise ValueError
        event = envelope['event']
        contact = event.get('wa_id') or (event.get('status') or {}).get('recipient_id')
        if isinstance(contact, str) and Conversation.objects.filter(account=account,
                external_contact_id__in=(contact, contact.lstrip('+'))).exclude(privacy_state='active').exists():
            row.state, row.sealed = 'suppressed', b''
        else:
            with transaction.atomic():
                if row.kind in ('message', 'history'):
                    _message(ref.binding, event)
                elif row.kind == 'status':
                    _status(ref.binding, event)
                elif row.kind == 'contact_preference':
                    _preference(ref.binding, event)
                else:
                    raise ValidationError('此回调类型需要核对。')
            row.state, row.sealed = 'processed', b''
    except MaintenanceUnavailable:
        raise
    except (InvalidToken, ValueError, TypeError, KeyError, ValidationError, PermissionDenied, api.CommandConflict):
        row.state, row.error_code = 'attention', 'webhook_needs_review'
        Event.objects.create(site_id=ref.binding.account.inbox.site_id, event_type='channel.webhook_needs_review',
            payload={'inbox_id': ref.binding.account.inbox_id, 'account_id': account.pk, 'receipt_id': str(row.key)})
    row.save(update_fields=['state', 'sealed', 'error_code', 'updated_at'])
    return row.state


def process_pending(*, batch_size=25, workspace_id=None, stopped=None):
    if type(batch_size) is not int or not 1 <= batch_size <= 100:
        raise ValueError('Invalid webhook batch size')
    rows = ChannelWebhookReceipt.objects.filter(state='pending', binding__account__inbox__site__enabled=True).filter(
        Q(kind='status') | Q(binding__account__receive_enabled=True, binding__connection__enabled=True))
    if workspace_id is not None:
        rows = rows.filter(binding__account__inbox__site_id=workspace_id)
    counts = {}
    for key in list(rows.order_by('created_at', 'key').values_list('key', flat=True)[:batch_size]):
        if stopped is not None and stopped.is_set():
            break
        state = process_one(key)
        counts[state] = counts.get(state, 0) + 1
    return counts
