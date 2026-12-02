"""Bounded provider transport; no database, CRM or credential-store imports."""
import json
from pathlib import Path
import re
import urllib.error
import urllib.parse
import urllib.request

from .types import WhatsAppCloudError, WhatsAppPolicyError


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, new_url):
        return None


class JsonTransport:
    def __init__(self, *, opener=None, timeout=20, max_response_bytes=5 * 1024 * 1024):
        self.opener = opener or urllib.request.build_opener(NoRedirect())
        self.timeout = max(1, min(60, int(timeout)))
        if type(max_response_bytes) is not int or not 1 <= max_response_bytes <= 5 * 1024 * 1024:
            raise WhatsAppPolicyError('响应限额无效。')
        self.max_response_bytes = max_response_bytes

    def request(self, *, url, body, content_type, headers, method='POST'):
        if method not in ('GET', 'POST') or (method == 'GET' and body is not None):
            raise WhatsAppPolicyError('不支持的渠道请求方法。')
        destination = urllib.parse.urlsplit(url)
        if (destination.scheme != 'https' or destination.hostname not in ('graph.facebook.com', 'api.ycloud.com')
                or destination.username or destination.password or destination.fragment or destination.port not in (None, 443)):
            raise WhatsAppPolicyError('WhatsApp请求只能发往受支持的服务商。')
        request = urllib.request.Request(url, data=body, method=method,
                    headers={'Accept': 'application/json', 'Content-Type': content_type, **headers})
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                raw = response.read(self.max_response_bytes + 1)
                request_id = str(response.headers.get('x-fb-trace-id') or response.headers.get('x-fb-request-id')
                                 or response.headers.get('x-request-id') or response.headers.get('request-id') or '')[:255]
        except urllib.error.HTTPError as error:
            try:
                raw = error.read(65537)
            finally:
                error.close()
            code = 'http_' + str(error.code)
            try:
                parsed = json.loads(raw) if len(raw) <= 65536 else {}
                nested = parsed.get('error') if isinstance(parsed, dict) else None
                value = str(nested.get('code', '')) if isinstance(nested, dict) else ''
                if value and re.fullmatch(r'[A-Za-z0-9_.:-]{1,100}', value):
                    code = value
            except (ValueError, UnicodeError):
                pass
            # A 5xx or unexpected redirect may arrive after acceptance. Never
            # turn those observations into a guaranteed-safe automatic resend.
            raise WhatsAppCloudError('服务商请求未完成，请核对投递结果。', code=code,
                    http_status=error.code, retryable=error.code == 429,
                    ambiguous=error.code >= 500 or 300 <= error.code < 400) from None
        except (TimeoutError, urllib.error.URLError, OSError):
            raise WhatsAppCloudError('服务商连接结果未知，请先核对再重试。', code='ambiguous_transport', ambiguous=True) from None
        if len(raw) > self.max_response_bytes:
            raise WhatsAppCloudError('服务商响应过大，投递结果未知。', code='response_too_large', ambiguous=True, request_id=request_id)
        try:
            parsed = json.loads(raw.decode('utf-8', errors='strict'))
        except (ValueError, UnicodeError):
            raise WhatsAppCloudError('服务商响应无法解析，投递结果未知。', code='invalid_json', ambiguous=True, request_id=request_id) from None
        if not isinstance(parsed, dict):
            raise WhatsAppCloudError('服务商响应格式无效，投递结果未知。', code='invalid_response', ambiguous=True, request_id=request_id)
        if parsed.get('error') or parsed.get('errorCode'):
            raise WhatsAppCloudError('服务商拒绝了请求。', code='provider_rejected', request_id=request_id)
        return parsed, request_id


def media_bytes(path):
    path = Path(path)
    limit = 64 * 1024 * 1024
    try:
        with path.open('rb') as source:
            body = source.read(limit + 1)
        if len(body) > limit:
            raise WhatsAppPolicyError('待上传附件超出应用限额。')
        return body
    except OSError:
        raise WhatsAppCloudError('无法读取待上传的私有附件。', code='media_read_error') from None


def validate_mime(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9.+-]+/[A-Za-z0-9.+-]+', value):
        raise WhatsAppPolicyError('附件类型无效。')


def credential(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 8192 or '\r' in value or '\n' in value:
        raise WhatsAppPolicyError('服务商凭据未配置或格式无效。')
    return value
