"""Durable host BFF authorization. Network effects never own a DB transaction."""
from datetime import datetime, timedelta, timezone as datetime_timezone
import hashlib
import hmac
import re
import secrets
from types import SimpleNamespace
import uuid
from urllib.parse import urlsplit
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from pluginhost.models import (ServiceConnection, ServiceAuthorizationAttempt, ServiceDelegation,
                               ServiceRevocation)
from pluginhost.sdk_access import require_access
from .provider import Provider, ProviderError
from .transport import Endpoint
from .secrets import seal, unseal


class ConnectionConflict(ValueError):
    pass


class ConnectionBusy(ConnectionConflict):
    pass


class AuthorizationRequired(ConnectionConflict):
    pass


def binding(connection, purpose, user_id=None):
    return f'connection:v1:{connection.installation_id}:{connection.site_id}:{connection.pk}:{user_id or "-"}:{purpose}'


def endpoint_for(origin):
    policy = getattr(settings, 'SITEOS_SERVICE_NETWORK_POLICIES', {}).get(origin, {})
    return Endpoint(origin, private_networks=policy.get('private_networks', ()),
                    allow_loopback_http=policy.get('allow_loopback_http', False))


@sensitive_variables()
def provider_for(connection):
    value = unseal(connection.client_secret_cipher, binding(connection, 'client'))
    return Provider(endpoint_for(connection.origin), client_id=connection.client_id,
                    client_secret=value['client_secret'], callback_uri=connection.callback_uri)


def checked(context, connection_id, permission='connections.use', *, lock=False):
    fresh = require_access(context.actor, context.plugin_id, context.site.pk, permission)
    rows = ServiceConnection.objects.select_for_update() if lock else ServiceConnection.objects
    connection = rows.filter(pk=connection_id, site_id=fresh.site.pk, installation_id=fresh.plugin_id).first()
    if connection is None or not connection.enabled:
        raise PermissionDenied('当前站点的连接不可用。')
    return connection, fresh


def _scopes(value):
    return (isinstance(value, list) and 2 <= len(value) <= 32
            and all(isinstance(scope, str) and re.fullmatch('[A-Za-z0-9_.:]{1,80}', scope) for scope in value)
            and len(set(value)) == len(value)
            and {'openid', 'workspaces.read'} <= set(value))


@transaction.atomic
@sensitive_variables()
def create_connection(context, *, key, label, origin, callback_uri, client_id, client_secret, scopes,
                      workspace_id=None, workspace_key=None):
    context = require_access(context.actor, context.plugin_id, context.site.pk, 'connections.manage')
    endpoint = endpoint_for(origin)
    try:
        callback = urlsplit(callback_uri)
        if (callback.scheme != 'https' or not callback.hostname or callback.username is not None
                or callback.password is not None or callback.query or callback.fragment or '*' in callback.hostname
                or not callback.path.startswith('/') or len(callback_uri) > 1000
                or any(c.isspace() or ord(c) < 32 for c in callback_uri)
                or (callback.port is not None and not 1 <= callback.port <= 65535)
                or not isinstance(key, uuid.UUID) or not isinstance(label, str) or not 1 <= len(label.strip()) <= 120
                or not isinstance(client_id, str) or not 1 <= len(client_id) <= 255
                or not isinstance(client_secret, str) or not 8 <= len(client_secret) <= 4096
                or any(ord(c) < 32 for c in client_id + client_secret) or not _scopes(scopes)
                or (workspace_id is None) != (workspace_key is None)
                or (workspace_id is not None and (type(workspace_id) is not int or not 1 <= workspace_id < 2**63))):
            raise ValueError()
        if workspace_key is not None:
            workspace_key = uuid.UUID(str(workspace_key))
    except (ValueError, TypeError):
        raise ConnectionConflict('连接名称、回调、客户端或授权范围无效。') from None
    # Existing host Site serializes this operation without adopting any remote
    # database. Replayed browser creation cannot create another connection.
    type(context.site).objects.select_for_update().get(pk=context.site.pk)
    if ServiceConnection.objects.filter(pk=key).exists():
        raise ConnectionConflict('连接标识已使用，请返回列表核对。')
    connection = ServiceConnection(id=key, installation_id=context.plugin_id, site=context.site,
        created_by=context.actor, label=label.strip(), origin=endpoint.origin, callback_uri=callback_uri,
        client_id=client_id, scopes=scopes, remote_workspace_id=workspace_id, remote_workspace_key=workspace_key)
    connection.client_secret_cipher = seal({'client_secret': client_secret}, binding(connection, 'client'))
    connection.save(force_insert=True)
    return connection


@transaction.atomic
@sensitive_variables()
def begin_authorization(context, *, connection_id, session_key):
    connection, context = checked(context, connection_id, lock=True)
    if not isinstance(session_key, str) or not 16 <= len(session_key) <= 200:
        raise ConnectionConflict('需要当前有效的浏览器会话。')
    scopes = [scope for scope in connection.scopes if scope in ('openid', 'workspaces.read') or scope in context.permissions]
    if not _scopes(scopes):
        raise PermissionDenied('当前人员没有连接所需的权限。')
    state, nonce, verifier = secrets.token_urlsafe(48), secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    attempt = ServiceAuthorizationAttempt(connection=connection, user=context.actor,
        connection_revision=connection.revision, state_digest=hashlib.sha256(state.encode()).hexdigest(),
        session_digest=hashlib.sha256(session_key.encode()).hexdigest(), expires_at=timezone.now() + timedelta(minutes=5))
    attempt.payload_cipher = seal({'nonce': nonce, 'verifier': verifier, 'scopes': scopes},
                                 binding(connection, 'attempt:' + str(attempt.pk), context.actor.pk))
    # authorize() only constructs the vetted standard URL; no network occurs.
    url = provider_for(connection).authorize(state=state, nonce=nonce, verifier=verifier, scopes=scopes)
    attempt.save(force_insert=True)
    return {'attempt_id': str(attempt.pk), 'state': state, 'authorization_url': url}


@sensitive_variables()
def _enqueue_revocation(connection, tokens):
    job = ServiceRevocation(connection=connection)
    client = unseal(connection.client_secret_cipher, binding(connection, 'client'))
    job.payload_cipher = seal({'origin': connection.origin, 'client_id': connection.client_id,
        'callback_uri': connection.callback_uri, 'client_secret': client['client_secret'], 'tokens': tokens},
        binding(connection, 'revocation:' + str(job.pk)))
    job.save(force_insert=True)
    return job


def _expire_at(tokens):
    return datetime.fromtimestamp(tokens['expires_at'], tz=datetime_timezone.utc)


@sensitive_variables()
def finish_authorization(context, *, state, session_key, response_url):
    if transaction.get_connection().in_atomic_block:
        raise ConnectionConflict('服务授权需要独立的非事务请求执行范围。')
    if (not isinstance(state, str) or not 16 <= len(state) <= 200
            or not isinstance(session_key, str) or not 16 <= len(session_key) <= 200):
        raise ConnectionConflict('授权状态无效。')
    attempt = ServiceAuthorizationAttempt.objects.filter(state_digest=hashlib.sha256(state.encode()).hexdigest()).first()
    if attempt is None:
        raise ConnectionConflict('授权尝试不存在。')
    with transaction.atomic():
        connection, context = checked(context, attempt.connection_id, lock=True)
        attempt = ServiceAuthorizationAttempt.objects.select_for_update().get(pk=attempt.pk)
        if (attempt.user_id != context.actor.pk or attempt.connection_revision != connection.revision
                or attempt.consumed_at is not None or attempt.expires_at <= timezone.now()
                or not hmac.compare_digest(attempt.session_digest, hashlib.sha256(session_key.encode()).hexdigest())):
            raise ConnectionConflict('授权已过期、已使用，或不属于当前浏览器及人员。')
        payload = unseal(attempt.payload_cipher, binding(connection, 'attempt:' + str(attempt.pk), context.actor.pk))
        attempt.consumed_at, attempt.outcome = timezone.now(), 'claimed'
        attempt.save(update_fields=['consumed_at', 'outcome'])
    result = None
    try:
        provider = provider_for(connection)
        result = provider.exchange(response_url=response_url, state=state, verifier=payload['verifier'],
                                   nonce=payload['nonce'], scopes=payload['scopes'])
        instance = provider.instance(result['tokens'])
        instance_key = uuid.UUID(instance['instance_key'])
        if instance.get('api_version') != '1':
            raise ConnectionConflict('服务 API 版本不兼容。')
        remote_workspaces = provider.workspaces(result['tokens'])['results']
        if connection.remote_workspace_id is not None and not any(row.get('id') == connection.remote_workspace_id
                and row.get('key') == str(connection.remote_workspace_key) for row in remote_workspaces):
            raise ConnectionConflict('选定工作区不在当前服务授权范围，或标识已改变。')
        with transaction.atomic():
            current, context = checked(context, connection.pk, lock=True)
            if current.revision != attempt.connection_revision:
                raise ConnectionConflict('连接配置已改变。')
            if current.remote_instance_key is not None and current.remote_instance_key != instance_key:
                raise ConnectionConflict('服务安装标识已改变，请核对目标实例。')
            delegation = ServiceDelegation.objects.select_for_update().filter(connection=current, user=context.actor).first()
            if delegation and delegation.subject != result['subject']:
                raise ConnectionConflict('远程人员身份与原映射不同；不能静默替换。')
            if delegation and delegation.tokens_cipher:
                _enqueue_revocation(current, unseal(delegation.tokens_cipher, binding(current, 'tokens', context.actor.pk)))
            delegation = delegation or ServiceDelegation(connection=current, user=context.actor, subject=result['subject'],
                                                         connection_revision=current.revision)
            tokens = {**result['tokens'], 'oidc_nonce': payload['nonce']}
            delegation.tokens_cipher = seal(tokens, binding(current, 'tokens', context.actor.pk))
            delegation.expires_at, delegation.state = _expire_at(tokens), 'active'
            delegation.connection_revision = current.revision
            delegation.refresh_lease, delegation.refresh_started_at = None, None
            delegation.revision += 1
            delegation.save()
            if current.remote_instance_key is None:
                current.remote_instance_key = instance_key
                current.save(update_fields=['remote_instance_key', 'updated_at'])
            ServiceAuthorizationAttempt.objects.filter(pk=attempt.pk).update(outcome='completed', payload_cipher=b'')
            return delegation
    except Exception:
        # Authorization codes are never retried after a possibly completed
        # exchange. A verified result that cannot be adopted is durably revoked.
        with transaction.atomic():
            if result is not None:
                _enqueue_revocation(connection, result['tokens'])
            ServiceAuthorizationAttempt.objects.filter(pk=attempt.pk).update(outcome='failed', payload_cipher=b'')
        raise ConnectionConflict('授权结果未接入；请核对人员、实例和范围后重新授权。') from None


def _invalidate(delegation, state='reauthorize'):
    delegation.state, delegation.tokens_cipher, delegation.expires_at = state, None, None
    delegation.refresh_lease, delegation.refresh_started_at = None, None
    delegation.revision += 1
    delegation.save()


@sensitive_variables()
def access_token(context, *, connection_id, scope):
    if transaction.get_connection().in_atomic_block:
        raise ConnectionConflict('服务请求不能包在宿主长事务内。')
    problem = None
    with transaction.atomic():
        connection, context = checked(context, connection_id, lock=True)
        if scope not in ('workspaces.read',) and scope not in context.permissions:
            raise PermissionDenied('当前人员没有所需的宿主权限。')
        delegation = ServiceDelegation.objects.select_for_update().filter(connection=connection, user=context.actor).first()
        if delegation is None or delegation.state in ('revoked', 'reauthorize') or not delegation.tokens_cipher:
            raise AuthorizationRequired('请先完成当前人员的服务授权。')
        if delegation.connection_revision != connection.revision:
            _invalidate(delegation)
            problem = AuthorizationRequired('连接已改变，需要重新授权。')
        elif delegation.state == 'refreshing':
            if delegation.refresh_started_at > timezone.now() - timedelta(seconds=60):
                raise ConnectionBusy('当前人员的令牌正在刷新，请稍后重试。')
            _invalidate(delegation)
            problem = AuthorizationRequired('上次刷新结果无法确认，需要重新授权。')
        else:
            tokens = unseal(delegation.tokens_cipher, binding(connection, 'tokens', context.actor.pk))
            if scope not in tokens['scope'].split():
                raise AuthorizationRequired('此能力尚未获得服务授权。')
            if delegation.expires_at > timezone.now() + timedelta(seconds=30):
                return tokens['access_token']
            lease = uuid.uuid4()
            delegation.state, delegation.refresh_lease = 'refreshing', lease
            delegation.refresh_started_at = timezone.now()
            delegation.save(update_fields=['state', 'refresh_lease', 'refresh_started_at', 'updated_at'])
    if problem:
        raise problem
    result = None
    try:
        provider = provider_for(connection)
        result = provider.refresh(tokens)
        fresh = {**result['tokens'], 'oidc_nonce': tokens['oidc_nonce']}
        if scope not in fresh['scope'].split():
            raise ProviderError('服务刷新后不再授权当前能力。')
        if result.get('id_token') and provider.identity({'id_token': result['id_token'],
                'access_token': fresh['access_token']}, tokens['oidc_nonce'], refresh=True) != delegation.subject:
            raise ProviderError('刷新不能改变远程人员身份。')
        with transaction.atomic():
            current, context = checked(context, connection_id, lock=True)
            row = ServiceDelegation.objects.select_for_update().get(pk=delegation.pk)
            if current.revision != connection.revision or row.state != 'refreshing' or row.refresh_lease != lease:
                raise ConnectionConflict('刷新期间授权已改变。')
            if scope not in ('workspaces.read',) and scope not in context.permissions:
                raise PermissionDenied('宿主权限已撤销。')
            row.tokens_cipher = seal(fresh, binding(current, 'tokens', context.actor.pk))
            row.expires_at, row.state, row.refresh_lease, row.refresh_started_at = _expire_at(fresh), 'active', None, None
            row.revision += 1
            row.save()
        return fresh['access_token']
    except Exception:
        with transaction.atomic():
            row = ServiceDelegation.objects.select_for_update().get(pk=delegation.pk)
            if row.state == 'refreshing' and row.refresh_lease == lease:
                _invalidate(row)
            _enqueue_revocation(connection, result['tokens'] if result else tokens)
        raise AuthorizationRequired('刷新结果无法确认，需要重新授权；旧刷新凭据不会重放。') from None


@transaction.atomic
@sensitive_variables()
def disconnect_person(context, *, connection_id):
    connection, context = checked(context, connection_id, lock=True)
    row = ServiceDelegation.objects.select_for_update().filter(connection=connection, user=context.actor).first()
    if row and row.tokens_cipher:
        tokens = unseal(row.tokens_cipher, binding(connection, 'tokens', context.actor.pk))
        _enqueue_revocation(connection, tokens)
        _invalidate(row, 'revoked')
    ServiceAuthorizationAttempt.objects.filter(connection=connection, user=context.actor,
        consumed_at__isnull=True).update(consumed_at=timezone.now(), outcome='cancelled', payload_cipher=b'')


def _invalidate_people(connection):
    for row in ServiceDelegation.objects.select_for_update().filter(connection=connection):
        if row.tokens_cipher:
            _enqueue_revocation(connection, unseal(row.tokens_cipher, binding(connection, 'tokens', row.user_id)))
        _invalidate(row)
    ServiceAuthorizationAttempt.objects.filter(connection=connection, consumed_at__isnull=True).update(
        consumed_at=timezone.now(), outcome='cancelled', payload_cipher=b'')


@transaction.atomic
def set_connection_enabled(context, *, connection_id, enabled, expected_revision):
    context = require_access(context.actor, context.plugin_id, context.site.pk, 'connections.manage')
    connection = ServiceConnection.objects.select_for_update().filter(pk=connection_id,
        installation_id=context.plugin_id, site_id=context.site.pk).first()
    if connection is None:
        raise PermissionDenied('连接不属于当前站点和插件。')
    if type(enabled) is not bool or type(expected_revision) is not int or connection.revision != expected_revision:
        raise ConnectionConflict('连接状态或版本已改变。')
    if connection.enabled == enabled:
        return connection
    _invalidate_people(connection)
    connection.enabled, connection.revision = enabled, connection.revision + 1
    connection.save(update_fields=['enabled', 'revision', 'updated_at'])
    return connection


def bind_workspace(context, *, connection_id, workspace_id, workspace_key, expected_revision):
    if transaction.get_connection().in_atomic_block:
        raise ConnectionConflict('工作区核对需要非事务的服务执行范围。')
    connection, _ = checked(context, connection_id, 'connections.manage')
    if type(workspace_id) is not int or not 1 <= workspace_id < 2**63 or type(expected_revision) is not int:
        raise ConnectionConflict('远程工作区或版本无效。')
    try:
        workspace_key = uuid.UUID(str(workspace_key))
    except (ValueError, TypeError):
        raise ConnectionConflict('远程工作区标识无效。') from None
    token = access_token(context, connection_id=connection_id, scope='workspaces.read')
    provider = provider_for(connection)
    identity = provider.instance({'access_token': token})
    workspaces = provider.workspaces({'access_token': token}).get('results', [])
    if (identity.get('instance_key') != str(connection.remote_instance_key)
            or not any(row.get('id') == workspace_id and row.get('key') == str(workspace_key) for row in workspaces)):
        raise ConnectionConflict('远程实例或工作区不在已核对的授权范围。')
    with transaction.atomic():
        current, _ = checked(context, connection_id, 'connections.manage', lock=True)
        if current.revision != expected_revision or current.revision != connection.revision:
            raise ConnectionConflict('连接已更新，请核对最新状态。')
        if current.remote_workspace_id == workspace_id and current.remote_workspace_key == workspace_key:
            return current
        _invalidate_people(current)
        current.remote_workspace_id, current.remote_workspace_key = workspace_id, workspace_key
        current.revision += 1
        current.save(update_fields=['remote_workspace_id', 'remote_workspace_key', 'revision', 'updated_at'])
        return current


@sensitive_variables()
def process_revocation(job_id):
    if transaction.get_connection().in_atomic_block:
        raise ConnectionConflict('远程撤销需要独立的非事务执行范围。')
    with transaction.atomic():
        row = ServiceRevocation.objects.select_for_update().select_related('connection').get(pk=job_id)
        if row.state == 'done':
            return
        if row.state == 'running' and row.started_at > timezone.now() - timedelta(seconds=60):
            raise ConnectionBusy('撤销任务正在执行。')
        lease = uuid.uuid4()
        row.state, row.lease, row.started_at = 'running', lease, timezone.now()
        row.save(update_fields=['state', 'lease', 'started_at'])
        payload = unseal(row.payload_cipher, binding(row.connection, 'revocation:' + str(row.pk)))
    # Snapshot credentials and origin are immutable, even if configuration is
    # later disabled. RFC7009 revocation is safe to retry, unlike token refresh.
    snapshot = SimpleNamespace(pk=row.connection_id, installation_id=row.connection.installation_id,
        site_id=row.connection.site_id, origin=payload['origin'], client_id=payload['client_id'],
        callback_uri=payload['callback_uri'])
    snapshot.client_secret_cipher = seal({'client_secret': payload['client_secret']}, binding(snapshot, 'client'))
    try:
        provider_for(snapshot).revoke(payload['tokens'])
    except Exception:
        ServiceRevocation.objects.filter(pk=row.pk, lease=lease).update(state='queued', lease=None)
        raise ProviderError('远程撤销未确认，任务已保留。') from None
    ServiceRevocation.objects.filter(pk=row.pk, lease=lease).update(
        state='done', lease=None, payload_cipher=b'', finished_at=timezone.now())
