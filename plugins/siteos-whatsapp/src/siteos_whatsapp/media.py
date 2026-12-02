"""Bounded inbound media reader extracted from the established channel rules."""
import base64
import hashlib
import re
import urllib.error
import urllib.parse
import urllib.request
from .types import WhatsAppCloudError, WhatsAppPolicyError

ALLOWED = {
    'image': {'image/jpeg', 'image/png', 'image/webp'}, 'sticker': {'image/webp'},
    'video': {'video/mp4', 'video/3gpp'},
    'audio': {'audio/aac', 'audio/mp4', 'audio/mpeg', 'audio/amr', 'audio/ogg', 'audio/opus'},
    'document': {'application/pdf', 'text/plain', 'application/msword', 'application/vnd.ms-excel',
        'application/vnd.ms-powerpoint', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        'application/vnd.openxmlformats-officedocument.presentationml.presentation'},
}


def safe_url(provider, value):
    try:
        url = urllib.parse.urlsplit(value)
        if (url.scheme != 'https' or not url.hostname or url.username or url.password or url.fragment
                or url.port not in (None, 443) or any(ord(c) < 32 or c.isspace() for c in value)):
            raise ValueError
        host = url.hostname.lower()
        if provider == 'meta':
            if host != 'graph.facebook.com' and not any(host.endswith(suffix) for suffix in ('.facebook.com', '.fbcdn.net', '.fbsbx.com')):
                raise ValueError
        elif provider == 'ycloud':
            if host != 'api.ycloud.com' or not url.path.startswith('/v2/whatsapp/media/download/'):
                raise ValueError
        else:
            raise ValueError
    except (ValueError, TypeError):
        raise WhatsAppPolicyError('媒体地址不在受信任的服务商范围。') from None
    return value


def validate_content(content, mime, kind, *, limit, expected_sha256=''):
    mime = mime.split(';')[0].strip().lower()
    if not content or len(content) > limit or mime not in ALLOWED.get(kind, set()):
        raise WhatsAppPolicyError('媒体为空、类型不支持或超出大小限制。')
    if expected_sha256:
        digest = hashlib.sha256(content).digest()
        if expected_sha256 not in (digest.hex(), base64.b64encode(digest).decode()):
            raise WhatsAppPolicyError('媒体内容摘要与平台记录不一致。')
    return mime


class ValidatedRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, provider):
        self.provider = provider
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        safe_url(self.provider, newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def retrieve(client, *, provider, external_media_id, kind, reference, limit):
    if provider == 'meta':
        if not re.fullmatch(r'[0-9]{1,255}', external_media_id):
            raise WhatsAppPolicyError('Meta 媒体 ID 无效。')
        metadata, _ = client._http.request(url=f'https://graph.facebook.com/{client.api_version}/{external_media_id}',
            body=None, content_type='application/json', headers={'Authorization': 'Bearer ' + client.token}, method='GET')
        url = metadata.get('url', '')
        headers = {'Authorization': 'Bearer ' + client.token}
        declared_mime = metadata.get('mime_type', '')
    elif provider == 'ycloud':
        url = reference.get('link', '')
        headers = {'X-API-Key': client.api_key}
        declared_mime = reference.get('mime_type', '')
    else:
        raise WhatsAppPolicyError('当前渠道不能读取媒体。')
    safe_url(provider, url)
    request = urllib.request.Request(url, headers=headers, method='GET')
    opener = urllib.request.build_opener(ValidatedRedirect(provider))
    try:
        with opener.open(request, timeout=20) as response:
            safe_url(provider, response.geturl())
            size = response.headers.get('Content-Length')
            if size and (not size.isdigit() or int(size) > limit):
                raise WhatsAppPolicyError('平台媒体超出允许大小。')
            content = response.read(limit + 1)
            mime = declared_mime or response.headers.get('Content-Type', '')
    except urllib.error.HTTPError as error:
        error.close()
        raise WhatsAppCloudError('平台附件暂不可读或已过期，请核对。', code='media_http') from None
    except (OSError, TimeoutError, urllib.error.URLError):
        raise WhatsAppCloudError('平台附件读取失败，请稍后重试。', code='media_transport') from None
    mime = validate_content(content, mime, kind, limit=limit, expected_sha256=reference.get('sha256', ''))
    return content, mime
