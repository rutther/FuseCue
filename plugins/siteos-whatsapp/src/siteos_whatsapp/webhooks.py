from __future__ import annotations
import hashlib
import hmac
import json
from typing import Any
from .types import InboundEventError

MAX_WEBHOOK_BYTES = 2_000_000
MAX_WEBHOOK_CONTAINER_ITEMS = 1000
WHATSAPP_DELIVERY_STATUSES = frozenset({'sent', 'delivered', 'read', 'failed', 'deleted', 'warning'})

def verify_sha256_signature(raw_body: bytes, signature_header: str, app_secret: str) -> bool:
    supplied = str(signature_header or '').strip()
    if not supplied.startswith('sha256=') or not app_secret:
        return False
    expected = hmac.new(app_secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(supplied.removeprefix('sha256='), expected)

def _webhook_items(container: dict[str, Any], key: str) -> list[Any]:
    """Return a bounded event array without iterating attacker-controlled scalars.

    Missing and null optional arrays are empty.  A present non-array value is a
    malformed envelope, not an unsupported event that may be acknowledged.
    """

    value = container.get(key)
    if value is None:
        return []
    if not isinstance(value, list):
        raise InboundEventError(f'Webhook 字段 {key} 必须是数组。')
    if len(value) > MAX_WEBHOOK_CONTAINER_ITEMS:
        raise InboundEventError(f'Webhook 字段 {key} 项目过多。')
    return value

def whatsapp_webhook_events(payload: dict[str, Any]) -> list[dict[str, Any]]:
    if payload.get('object') != 'whatsapp_business_account':
        return []
    events: list[dict[str, Any]] = []
    for entry in _webhook_items(payload, 'entry'):
        if not isinstance(entry, dict):
            continue
        waba_id = str(entry.get('id') or '').strip()
        for change in _webhook_items(entry, 'changes'):
            if not isinstance(change, dict):
                continue
            field = str(change.get('field') or '').strip()
            value = change.get('value') if isinstance(change.get('value'), dict) else {}
            metadata = value.get('metadata') if isinstance(value.get('metadata'), dict) else {}
            phone_number_id = str(metadata.get('phone_number_id') or '').strip()
            if field in {'history', 'smb_app_state_sync'}:
                if not phone_number_id:
                    continue
                fingerprint_material = {
                    'field': field,
                    'waba_id': waba_id,
                    'phone_number_id': phone_number_id,
                    'value': value,
                }
                event_fingerprint = hashlib.sha256(
                    json.dumps(
                        fingerprint_material,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(',', ':'),
                    ).encode('utf-8')
                ).hexdigest()
                events.append(
                    {
                        'event_type': 'history' if field == 'history' else 'contact_sync',
                        'waba_id': waba_id,
                        'phone_number_id': phone_number_id,
                        'event_fingerprint': event_fingerprint,
                        'value': value,
                    }
                )
                continue
            if field == 'smb_message_echoes':
                for message in _webhook_items(value, 'message_echoes'):
                    if not isinstance(message, dict):
                        continue
                    message_id = str(message.get('id') or '').strip()
                    wa_id = str(message.get('to') or '').strip()
                    if not phone_number_id or not message_id or not wa_id:
                        continue
                    events.append(
                        {
                            'event_type': 'message_echo',
                            'waba_id': waba_id,
                            'phone_number_id': phone_number_id,
                            'message_id': message_id,
                            'wa_id': wa_id,
                            'contact': {},
                            'message': message,
                            'value': value,
                        }
                    )
                continue
            if field != 'messages':
                continue
            contacts = _webhook_items(value, 'contacts')
            contacts_by_wa_id = {
                str(item.get('wa_id') or ''): item
                for item in contacts
                if isinstance(item, dict) and item.get('wa_id')
            }
            for message in _webhook_items(value, 'messages'):
                if not isinstance(message, dict):
                    continue
                message_id = str(message.get('id') or '').strip()
                wa_id = str(message.get('from') or '').strip()
                if not phone_number_id or not message_id:
                    continue
                events.append(
                    {
                        'event_type': 'message',
                        'waba_id': waba_id,
                        'phone_number_id': phone_number_id,
                        'message_id': message_id,
                        'wa_id': wa_id,
                        'contact': contacts_by_wa_id.get(wa_id, {}),
                        'message': message,
                        'value': value,
                    }
                )
            for status in _webhook_items(value, 'statuses'):
                if not isinstance(status, dict):
                    continue
                message_id = str(status.get('id') or '').strip()
                delivery_status = str(status.get('status') or '').strip().lower()
                if not phone_number_id or not message_id or delivery_status not in WHATSAPP_DELIVERY_STATUSES:
                    continue
                fingerprint_material = {
                    'message_id': message_id,
                    'status': delivery_status,
                    'timestamp': str(status.get('timestamp') or ''),
                    'recipient_id': str(status.get('recipient_id') or ''),
                    'conversation': status.get('conversation') if isinstance(status.get('conversation'), dict) else {},
                    'errors': status.get('errors') if isinstance(status.get('errors'), list) else [],
                }
                event_fingerprint = hashlib.sha256(
                    json.dumps(
                        fingerprint_material,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(',', ':'),
                    ).encode('utf-8')
                ).hexdigest()
                events.append(
                    {
                        'event_type': 'status',
                        'waba_id': waba_id,
                        'phone_number_id': phone_number_id,
                        'message_id': message_id,
                        'delivery_status': delivery_status,
                        'event_fingerprint': event_fingerprint,
                        'status': status,
                        'value': value,
                    }
                )
    return events

def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InboundEventError('Webhook JSON包含重复字段。')
        result[key] = value
    return result


def _body(raw):
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_WEBHOOK_BYTES:
        raise InboundEventError('Webhook请求体为空或超出限额。')
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=_object,
                           parse_constant=lambda value: (_ for _ in ()).throw(InboundEventError('Webhook JSON数值无效。')))
    except (ValueError, UnicodeError, RecursionError):
        raise InboundEventError('Webhook JSON无法解析。') from None
    if not isinstance(value, dict):
        raise InboundEventError('Webhook JSON必须是对象。')
    return value


def parse_meta_body(raw, signature, secret):
    if (not isinstance(raw, bytes) or len(raw) > MAX_WEBHOOK_BYTES or not isinstance(secret, str)
            or not verify_sha256_signature(raw, signature, secret)):
        raise InboundEventError('Webhook签名无效。')
    return whatsapp_webhook_events(_body(raw))


def parse_ycloud_body(raw, signature, secret, *, account, now=None):
    from .ycloud import verify_ycloud_signature, ycloud_event_matches_account, ycloud_webhook_events
    if (not isinstance(raw, bytes) or len(raw) > MAX_WEBHOOK_BYTES or not isinstance(secret, str)
            or not verify_ycloud_signature(raw, signature, secret, now=now)):
        raise InboundEventError('Webhook签名无效。')
    payload = _body(raw)
    if not ycloud_event_matches_account(payload, account=account):
        raise InboundEventError('Webhook事件不属于此账号绑定。')
    return ycloud_webhook_events(payload, account=account)
