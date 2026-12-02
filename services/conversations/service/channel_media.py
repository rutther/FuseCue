"""User-requested inbound downloads reuse the existing private media store."""
import hashlib
import io
import json
import re
from cryptography.fernet import InvalidToken
from django.core.exceptions import PermissionDenied
from identity.models import ChannelMediaReference
from siteos_conversations import api
from siteos_conversations.models import Attachment
from .channel_credentials import _cipher
from . import media


def remember(attachment, values):
    reference = {key: values.get(key, '') for key in ('link', 'sha256', 'mime_type')}
    raw = json.dumps({'attachment': attachment.pk, 'binding': attachment.message.binding_id,
                      'reference': reference}, sort_keys=True, separators=(',', ':')).encode()
    ChannelMediaReference.objects.get_or_create(attachment=attachment, defaults={'sealed': _cipher().encrypt(raw)})


def retrieve(binding, attachment, reference):
    from .channel_runtime import client_for
    from siteos_whatsapp.media import retrieve as download
    return download(client_for(binding), provider=binding.connection.provider, external_media_id=attachment.external_media_id,
        kind=attachment.message.kind, reference=reference, limit=media._option('CONVERSATIONS_MEDIA_FILE_LIMIT', 25*1024**2))


def fetch_attachment(context, attachment_id):
    threads = api.visible_conversations(context).filter(privacy_state='active')
    row = Attachment.objects.select_related('message__binding__connection').filter(pk=attachment_id,
        message__conversation__in=threads, retired_at__isnull=True).first()
    if row is None:
        raise PermissionDenied('附件不在当前授权范围。')
    if row.status == 'ready':
        return row
    # Creating a persistent copy is an agent operation, not an anonymous GET.
    api._actor(context, 'conversations.reply')
    if row.message.direction != 'inbound' or row.message.binding_id is None or row.status != 'pending':
        raise PermissionDenied('附件尚不可读取。')
    stored = ChannelMediaReference.objects.filter(attachment=row).first()
    try:
        document = json.loads(_cipher().decrypt(bytes(stored.sealed))) if stored else {}
        if document.get('attachment') != row.pk or document.get('binding') != row.message.binding_id:
            raise ValueError
        reference = document['reference']
    except (InvalidToken, ValueError, KeyError, TypeError):
        raise media.MediaIntegrityError('平台附件引用不可用，请核对。') from None
    content, mime = retrieve(row.message.binding, row, reference)
    filename = re.sub(r'[\x00-\x1f/\\]', '_', row.filename)[:255] or 'attachment'
    reservation = media._reserve(context, row.message_id, received_attachment=row.pk,
        key='channel-media:' + str(row.pk), filename=filename, content_type=mime,
        size_bytes=len(content), sha256=hashlib.sha256(content).hexdigest())
    ready = media.upload(context, reservation.pk, io.BytesIO(content))
    ChannelMediaReference.objects.filter(attachment=row).update(sealed=b'')
    return ready
