"""Service-owned sealed credentials. No secret retrieval endpoint or env lookup.

The existing installation secret is required for database restoration. A distinct
derived encryption key separates provider credentials from Django signing. Key
rotation must retain SECRET_KEY_FALLBACKS until old credentials are replaced.
"""
import base64
import hashlib
import hmac
import json
import uuid
from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from identity.models import ChannelCredential, Workspace
from siteos_conversations.admission import admitted
from siteos_conversations.api import _actor, _text, CommandConflict


def _cipher():
    keys = [settings.SECRET_KEY, *getattr(settings, 'SECRET_KEY_FALLBACKS', [])]
    return MultiFernet([Fernet(base64.urlsafe_b64encode(hmac.new(key.encode(),
        b'siteos.conversations.channel-credentials.v1', hashlib.sha256).digest())) for key in keys])


def _decode(row):
    try:
        value = json.loads(_cipher().decrypt(bytes(row.sealed)))
        if (value['key'] != str(row.key) or value['workspace'] != row.workspace_id
                or value['provider'] != row.provider or not isinstance(value['values'], dict)):
            raise ValueError
        return value['values']
    except (InvalidToken, ValueError, KeyError, TypeError):
        raise PermissionDenied('渠道凭据不可用，请由管理员检查；原凭据未被改写。') from None


@admitted('write')
@transaction.atomic
def store(context, *, provider, values, idempotency_key):
    actor = _actor(context, 'conversations.admin')
    _text(idempotency_key, 100)
    fields = {'meta': {'token', 'app_secret', 'verify_token'}, 'ycloud': {'api_key', 'webhook_secret'}}
    if provider not in fields or not isinstance(values, dict) or set(values) != fields[provider]:
        raise ValidationError('请填写所选渠道所需的完整凭据。')
    if any(not isinstance(v, str) or not v.strip() or len(v) > 8192
           or any(ord(c) < 32 for c in v) for v in values.values()):
        raise ValidationError('渠道凭据格式无效。')
    Workspace.objects.select_for_update(no_key=True).get(pk=context.site.pk)
    row = ChannelCredential.objects.filter(workspace_id=context.site.pk, actor=actor,
                                          operation_key=idempotency_key).first()
    if row:
        if not row.enabled or row.provider != provider or _decode(row) != values:
            raise CommandConflict('此操作标识已用于其他凭据，请重新打开配置页面。')
    else:
        row = ChannelCredential(key=uuid.uuid4(), workspace_id=context.site.pk, actor=actor,
                                operation_key=idempotency_key, provider=provider)
        document = {'key': str(row.key), 'workspace': row.workspace_id, 'provider': provider, 'values': values}
        row.sealed = _cipher().encrypt(json.dumps(document, separators=(',', ':')).encode())
        row.save(force_insert=True)
    return 'secret:' + str(row.key)


def resolve(workspace_id, provider, reference):
    try:
        if not isinstance(reference, str) or not reference.startswith('secret:'):
            raise ValueError
        key = uuid.UUID(reference[7:])
    except (ValueError, TypeError, AttributeError):
        raise PermissionDenied('请先配置当前会话服务中的渠道凭据。') from None
    row = ChannelCredential.objects.filter(key=key, workspace_id=workspace_id,
                                          provider=provider, enabled=True, workspace__enabled=True).first()
    if row is None:
        raise PermissionDenied('当前工作区没有可用的渠道凭据。')
    return _decode(row)
