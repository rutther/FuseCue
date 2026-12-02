"""Pure WhatsApp text policy, independent of Django/CRM persistence."""
from datetime import timedelta
import re


def validate_text(*, recipient, body, last_inbound_at, now):
    if not isinstance(body, str) or not body.strip() or len(body) > 4096:
        raise ValueError('文本消息须为1至4096个字符。')
    if not isinstance(recipient, str) or not re.fullmatch(r'\+?[1-9][0-9]{5,14}', recipient):
        raise ValueError('收件号码无效。')
    if (last_inbound_at is None or last_inbound_at.tzinfo is None or now.tzinfo is None
            or not timedelta(0) <= now - last_inbound_at < timedelta(hours=24)):
        raise ValueError('客服窗口已关闭，请使用已批准模板。')
    return {'messaging_product': 'whatsapp', 'to': recipient.lstrip('+'),
            'type': 'text', 'text': {'body': body}}
