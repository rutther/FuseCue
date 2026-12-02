"""Context-bound AEAD. Keyring is deployment configuration outside business DB."""
import base64
import binascii
import hmac
import json
import re
import secrets
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.views.decorators.debug import sensitive_variables
from .transport import parse_json, ConnectionError


class SecretError(ValueError):
    pass


@sensitive_variables()
def _key(key_id):
    try:
        if not isinstance(key_id, str) or not re.fullmatch('[A-Za-z0-9_-]{1,48}', key_id):
            raise ValueError()
        encoded = getattr(settings, 'SITEOS_SERVICE_CONNECTOR_KEYS', {})[key_id]
        key = base64.b64decode(encoded, validate=True)
        if (len(key) != 32 or hmac.compare_digest(encoded.encode(), str(settings.SECRET_KEY).encode())
                or hmac.compare_digest(key, str(settings.SECRET_KEY).encode())):
            raise ValueError()
        return key
    except (KeyError, TypeError, ValueError, AttributeError, binascii.Error):
        raise SecretError('连接凭据密钥不可用；请恢复匹配的部署密钥，不能重新生成覆盖。') from None


@sensitive_variables()
def seal(value, context):
    try:
        if not isinstance(value, dict) or not isinstance(context, str) or not context or len(context) > 1000:
            raise ValueError()
        key_id = getattr(settings, 'SITEOS_SERVICE_CONNECTOR_ACTIVE_KEY', '')
        cipher = AESGCM(_key(key_id))
        nonce = secrets.token_bytes(12)
        body = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        if len(body) > 65536:
            raise ValueError()
        result = {'v': 1, 'kid': key_id, 'nonce': base64.b64encode(nonce).decode(),
                  'cipher': base64.b64encode(cipher.encrypt(nonce, body, context.encode())).decode()}
        return json.dumps(result, separators=(',', ':')).encode()
    except (TypeError, ValueError):
        raise SecretError('连接凭据无法加密，请核对部署密钥和数据。') from None


@sensitive_variables()
def unseal(value, context):
    try:
        if not isinstance(context, str) or not context or len(context) > 1000 or len(value) > 100000:
            raise ValueError()
        envelope = parse_json(bytes(value))
        if set(envelope) != {'v', 'kid', 'nonce', 'cipher'} or envelope['v'] != 1:
            raise ValueError()
        nonce = base64.b64decode(envelope['nonce'], validate=True)
        ciphertext = base64.b64decode(envelope['cipher'], validate=True)
        plaintext = AESGCM(_key(envelope['kid'])).decrypt(nonce, ciphertext, context.encode())
        return parse_json(plaintext)
    except (InvalidTag, TypeError, ValueError, KeyError, binascii.Error, ConnectionError):
        raise SecretError('连接凭据无法解密；上下文、密文或部署密钥不匹配。') from None
