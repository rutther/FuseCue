from __future__ import annotations
import json
from pathlib import Path
import re
from typing import Any
import urllib.parse
import uuid
from .http import JsonTransport, credential, media_bytes, validate_mime
from .types import WhatsAppCloudError, WhatsAppCloudResult, WhatsAppMediaUploadResult, WhatsAppPolicyError

class GraphWhatsAppCloudClient:
    def __init__(self, *, token, phone_number_id, api_version, timeout=20, opener=None):
        self.token = credential(token)
        if not isinstance(phone_number_id, str) or not re.fullmatch(r'[0-9]{1,40}', phone_number_id):
            raise WhatsAppPolicyError('Meta号码ID无效。')
        if not isinstance(api_version, str) or not re.fullmatch(r'v[0-9]{1,3}\.[0-9]{1,2}', api_version):
            raise WhatsAppPolicyError('请明确配置Meta API版本。')
        self.phone_number_id, self.api_version = phone_number_id, api_version
        self._http = JsonTransport(opener=opener, timeout=timeout)

    def _request(self, *, url, body, content_type):
        return self._http.request(url=url, body=body, content_type=content_type,
                                  headers={'Authorization': 'Bearer ' + self.token})

    def upload_media(self, *, path: Path, mime_type: str, filename: str) -> WhatsAppMediaUploadResult:
        validate_mime(mime_type)
        boundary = f'----siteos-{uuid.uuid4().hex}'
        safe_filename = Path(filename).name.replace('"', '').replace('\r', '').replace('\n', '')
        parts = [
            f'--{boundary}\r\nContent-Disposition: form-data; name="messaging_product"\r\n\r\nwhatsapp\r\n'.encode(),
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
                f'filename="{safe_filename}"\r\nContent-Type: {mime_type}\r\n\r\n'
            ).encode('utf-8'),
            b'',
            f'\r\n--{boundary}--\r\n'.encode(),
        ]
        try:
            parts[2] = media_bytes(path)
        except OSError as exc:
            raise WhatsAppCloudError(
                '无法读取待上传的 WhatsApp 私有附件。',
                code='media_read_error',
            ) from exc
        parsed, request_id = self._request(
            url=f'https://graph.facebook.com/{self.api_version}/{urllib.parse.quote(self.phone_number_id)}/media',
            body=b''.join(parts),
            content_type=f'multipart/form-data; boundary={boundary}',
        )
        media_id = str(parsed.get('id') or '').strip()
        if not media_id:
            raise WhatsAppCloudError('Meta 媒体上传响应缺少 Media ID。', request_id=request_id)
        return WhatsAppMediaUploadResult(media_id, request_id)

    def send_message(self, *, payload: dict[str, Any], idempotency_key: str) -> WhatsAppCloudResult:
        parsed, request_id = self._request(
            url=f'https://graph.facebook.com/{self.api_version}/{urllib.parse.quote(self.phone_number_id)}/messages',
            body=json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8'),
            content_type='application/json; charset=utf-8',
        )
        messages = parsed.get('messages') if isinstance(parsed.get('messages'), list) else []
        first = messages[0] if messages and isinstance(messages[0], dict) else {}
        message_id = str(first.get('id') or '').strip()
        if not message_id:
            raise WhatsAppCloudError(
                'Meta 发送响应缺少 Message ID，结果需要人工核对。',
                code='missing_message_id',
                ambiguous=True,
                request_id=request_id,
            )
        return WhatsAppCloudResult(message_id, request_id, parsed)
