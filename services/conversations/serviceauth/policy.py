"""Local administrator policy; protocol and token minting stay in the provider."""
from django.core.exceptions import ValidationError, PermissionDenied
from django.conf import settings
from django.db import transaction
from siteos_conversations.models import Inbox, Event
from siteos_conversations.api import CommandConflict
from .config import SCOPES, MACHINE_SCOPES
from .models import Application, WorkspaceGrant
import secrets
import uuid
from urllib.parse import urlsplit


def valid_redirects(value, kind):
    if not isinstance(value, str) or len(value) > 2000:
        return False
    uris = value.split()
    if kind == 'machine':
        return not uris
    if not 1 <= len(uris) <= 5 or len(set(uris)) != len(uris):
        return False
    for uri in uris:
        try:
            parsed = urlsplit(uri)
            port = parsed.port  # Reject malformed ports instead of accepting an unusable callback.
            if (parsed.scheme != 'https' or not parsed.hostname or '*' in parsed.hostname
                    or parsed.username is not None or parsed.password is not None or parsed.fragment
                    or any(ord(c) < 33 for c in uri) or (port is not None and port < 1)):
                return False
        except (ValueError, TypeError):
            return False
    return True


@transaction.atomic
def register_client(context, *, key, name, kind, redirect_uris, scopes, all_inboxes, inbox_ids):
    # Serialize local registration/replay before creating any client or secret.
    type(context.site).objects.select_for_update().get(pk=context.site.pk)
    context.authorize('conversations.admin')
    if (not isinstance(key, uuid.UUID) or not isinstance(name, str) or not 1 <= len(name.strip()) <= 100
            or any(ord(c) < 32 for c in name) or kind not in ('delegated', 'machine')
            or not valid_redirects(redirect_uris, kind) or not valid_scopes(scopes, kind)
            or not valid_inboxes(all_inboxes, inbox_ids)):
        raise ValidationError('客户端名称、类型、回调或授权范围无效。')
    if Application.objects.filter(key=key).exists():
        raise CommandConflict('客户端已经创建，密钥不会再次显示；请返回列表核对。')
    if 'openid' in scopes and not settings.OAUTH2_PROVIDER.get('OIDC_ENABLED'):
        raise ValidationError('服务身份签名尚未配置，不能创建 OpenID 人员授权。', code='identity_unavailable')
    secret = secrets.token_urlsafe(48)
    application = Application.objects.create(key=key, name=name.strip(), user=context.actor,
        kind=kind, client_id='cv_' + secrets.token_urlsafe(24), client_secret=secret,
        hash_client_secret=True, client_type=Application.CLIENT_CONFIDENTIAL,
        authorization_grant_type=(Application.GRANT_AUTHORIZATION_CODE if kind == 'delegated'
                                  else Application.GRANT_CLIENT_CREDENTIALS),
        redirect_uris=' '.join(redirect_uris.split()), skip_authorization=False,
        algorithm='RS256' if kind == 'delegated' else '')
    set_grant(context, application_id=application.pk, scopes=scopes, all_inboxes=all_inboxes,
              inbox_ids=inbox_ids, enabled=True, expected_revision=0)
    application.refresh_from_db()
    Event.objects.create(site=context.site, event_type='connection.client_registered', payload={
        'actor_id': context.actor.pk, 'application_key': str(application.key), 'kind': kind})
    return {'application': application, 'client_secret': secret}


def valid_scopes(value, kind):
    allowed = MACHINE_SCOPES if kind == 'machine' else SCOPES.keys()
    return (isinstance(value, list) and 0 < len(value) <= len(SCOPES)
            and all(isinstance(v, str) and v in allowed for v in value) and len(value) == len(set(value)))


def valid_inboxes(all_inboxes, inbox_ids):
    return (type(all_inboxes) is bool and isinstance(inbox_ids, list) and len(inbox_ids) <= 200
            and all(type(v) is int and 0 < v < 2**63 for v in inbox_ids)
            and len(inbox_ids) == len(set(inbox_ids)) and (not all_inboxes or not inbox_ids))


@transaction.atomic
def set_grant(context, *, application_id, scopes, all_inboxes, inbox_ids, enabled, expected_revision):
    context.authorize('conversations.admin')
    application = Application.objects.select_for_update().get(pk=application_id)
    if (not valid_scopes(scopes, application.kind) or not valid_inboxes(all_inboxes, inbox_ids)
            or type(enabled) is not bool or type(expected_revision) is not int or expected_revision < 0):
        raise ValidationError('连接权限或版本无效。')
    if Inbox.objects.filter(pk__in=inbox_ids, site_id=context.site.pk, enabled=True).count() != len(inbox_ids):
        raise PermissionDenied('收件范围不属于当前工作区。')
    grant = WorkspaceGrant.objects.select_for_update().filter(application=application, workspace=context.site).first()
    if (grant.revision if grant else 0) != expected_revision:
        raise CommandConflict('连接授权已更新。')
    grant = grant or WorkspaceGrant(application=application, workspace=context.site, revision=0)
    grant.scopes, grant.all_inboxes, grant.inbox_ids, grant.enabled = list(scopes), all_inboxes, list(inbox_ids), enabled
    grant.revision += 1
    grant.save()
    # Re-enabling never revives credentials from a previous authorization epoch.
    application.authorization_revision += 1
    application.save(update_fields=['authorization_revision', 'updated'])
    Event.objects.create(site=context.site, event_type='connection.grant_changed', payload={
        'actor_id': context.actor.pk, 'record_id': grant.pk, 'revision': grant.revision,
        'application_key': str(application.key), 'enabled': enabled})
    return grant


@transaction.atomic
def update_client(context, *, application_id, expected_revision, enabled=None, rotate_secret=False):
    context.authorize('conversations.admin')
    application = Application.objects.select_for_update().get(pk=application_id)
    if application.user_id != context.actor.pk and not context.actor.is_superuser:
        raise PermissionDenied('只能维护自己管理的连接客户端。')
    if (type(expected_revision) is not int or expected_revision != application.authorization_revision
            or type(rotate_secret) is not bool or (enabled is not None and type(enabled) is not bool)
            or (enabled is None and not rotate_secret)):
        raise CommandConflict('客户端状态或版本无效，请重新读取。')
    secret = secrets.token_urlsafe(48) if rotate_secret else None
    if secret is not None:
        application.client_secret = secret
        application.hash_client_secret = True
    if enabled is not None:
        application.enabled = enabled
    application.authorization_revision += 1
    application.save()
    Event.objects.create(site=context.site, event_type='connection.client_changed', payload={
        'actor_id': context.actor.pk, 'application_key': str(application.key),
        'revision': application.authorization_revision, 'enabled': application.enabled,
        'secret_rotated': rotate_secret})
    return {'application': application, 'client_secret': secret}
