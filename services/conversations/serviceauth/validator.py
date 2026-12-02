"""Narrow policy hooks over the provider's standard protocol implementation."""
import hashlib
from urllib.parse import urlsplit
from django.core.exceptions import PermissionDenied
from django.db import transaction
from oauthlib.oauth2 import InvalidGrantError, InvalidScopeError
from oauthlib.oauth2.rfc6749.errors import CustomOAuth2Error
from oauth2_provider.oauth2_validators import OAuth2Validator
from oauth2_provider.settings import oauth2_settings
from identity.models import Membership
from identity.access import SCOPES as ROLE_SCOPES
from .config import resource_uri
from .models import Application, AccessToken, RefreshToken, PersonSubject, WorkspaceGrant
from .policy import valid_scopes, valid_inboxes


def role_scopes(role):
    scopes = set(ROLE_SCOPES[role]) | {'openid', 'workspaces.read'}
    if 'conversations.read' in scopes:
        scopes.add('panels.read')
    if 'conversations.manage' in scopes:
        scopes.add('events.read')
    return scopes


def eligible_grants(application, user=None):
    rows = WorkspaceGrant.objects.select_related('workspace').filter(application=application,
                                                    enabled=True, workspace__enabled=True)
    memberships = {}
    if application.kind == 'delegated':
        if user is None or not user.is_active or not user.is_staff:
            return []
        memberships = {row.workspace_id: row.role for row in Membership.objects.filter(
            user=user, enabled=True, workspace__enabled=True)}
    result = []
    for grant in rows:
        if (not valid_scopes(grant.scopes, application.kind)
                or not valid_inboxes(grant.all_inboxes, grant.inbox_ids)):
            continue
        scopes = set(grant.scopes)
        if application.kind == 'delegated':
            if grant.workspace_id not in memberships:
                continue
            scopes &= role_scopes(memberships[grant.workspace_id])
        if scopes:
            result.append((grant, scopes))
    return result


def resource_matches(uri, audiences):
    """Require this resource even when a stored token has an empty audience."""
    try:
        expected = resource_uri()
        actual, base = urlsplit(uri), urlsplit(expected)
        return (audiences == [expected] and actual.scheme == base.scheme and actual.netloc == base.netloc
                and (actual.path.startswith(base.path) or actual.path == '/oauth/userinfo/') and not actual.fragment)
    except (ValueError, TypeError):
        return False


class ServiceOAuthValidator(OAuth2Validator):
    def validate_jwt_bearer_token(self, token, scopes, request):
        # OIDC ID tokens authenticate the RP login; they are not API access
        # tokens. This resource server accepts its own opaque access tokens.
        return False

    def _check_and_set_request_resource(self, request):
        if not getattr(request, 'resource', None):
            original = None
            if request.grant_type == 'authorization_code':
                from .models import Grant
                original = Grant.objects.filter(application=request.client, code=request.code).first()
            elif request.grant_type == 'refresh_token':
                original = getattr(request, 'refresh_token_instance', None)
            if original is not None and original.resource == [resource_uri()]:
                request.resource = list(original.resource)
        return super()._check_and_set_request_resource(request)

    def validate_grant_type(self, client_id, grant_type, client, request, *args, **kwargs):
        allowed = ('authorization_code', 'refresh_token') if client.kind == 'delegated' else ('client_credentials',)
        return grant_type in allowed and super().validate_grant_type(client_id, grant_type, client, request, *args, **kwargs)

    def validate_scopes(self, client_id, scopes, client, request, *args, **kwargs):
        if not super().validate_scopes(client_id, scopes, client, request, *args, **kwargs):
            return False
        if 'openid' in scopes and (not oauth2_settings.OIDC_ENABLED or client.algorithm != 'RS256'):
            return False
        user = getattr(request, 'user', None)
        if client.kind == 'delegated' and user is None:
            # Authorization request validation precedes attaching the logged-in
            # resource owner. Recheck the person when the code is committed.
            available = set().union(*(set(row.scopes) for row in client.workspace_grants.filter(
                enabled=True, workspace__enabled=True) if valid_scopes(row.scopes, client.kind)))
        else:
            available = set().union(*(permitted for _, permitted in eligible_grants(client, user)))
        return bool(scopes) and set(scopes) <= available

    def _validate_resource_uris(self, request, resources):
        try:
            valid = resources == [resource_uri()]
        except ValueError:
            valid = False
        if not valid:
            raise CustomOAuth2Error(error='invalid_target', description='The resource is not approved.', request=request)
        return super()._validate_resource_uris(request, resources)

    @transaction.atomic
    def save_authorization_code(self, client_id, code, request, *args, **kwargs):
        request.client = Application.objects.select_for_update().get(pk=request.client.pk)
        if not request.client.is_usable(request) or not self.validate_scopes(client_id, request.scopes, request.client, request):
            raise InvalidScopeError(request=request)
        self._check_and_set_request_resource(request)
        return super().save_authorization_code(client_id, code, request, *args, **kwargs)

    def _create_authorization_code(self, request, code, expires=None):
        grant = super()._create_authorization_code(request, code, expires=expires)
        grant.authorization_revision = request.client.authorization_revision
        grant.save(update_fields=['authorization_revision'])
        return grant

    def validate_code(self, client_id, code, client, request, *args, **kwargs):
        from .models import Grant
        locked = Application.objects.select_for_update().get(pk=client.pk)
        row = Grant.objects.select_for_update().filter(application=locked, code=code).first()
        if row is None or row.authorization_revision != locked.authorization_revision:
            return False
        request.client = locked
        return super().validate_code(client_id, code, locked, request, *args, **kwargs)

    def _save_bearer_token(self, token, request, *args, **kwargs):
        request.client = Application.objects.select_for_update().get(pk=request.client.pk)
        if (not request.client.is_usable(request)
                or not self.validate_scopes(request.client.client_id, token['scope'].split(), request.client, request)):
            raise InvalidGrantError(request=request)
        if request.grant_type == 'authorization_code':
            from .models import Grant
            if not Grant.objects.filter(application=request.client, code=request.code,
                        authorization_revision=request.client.authorization_revision).exists():
                raise InvalidGrantError(request=request)
        result = super()._save_bearer_token(token, request, *args, **kwargs)
        AccessToken.objects.filter(application=request.client,
            token_checksum=hashlib.sha256(token['access_token'].encode()).hexdigest()).update(
                authorization_revision=request.client.authorization_revision)
        if token.get('refresh_token'):
            RefreshToken.objects.filter(application=request.client,
                token_checksum=hashlib.sha256(token['refresh_token'].encode()).hexdigest()).update(
                    authorization_revision=request.client.authorization_revision)
        return result

    def validate_refresh_token(self, refresh_token, client, request, *args, **kwargs):
        locked = Application.objects.select_for_update().get(pk=client.pk)
        row = RefreshToken.objects.select_for_update().filter(application=locked,
                token_checksum=hashlib.sha256(refresh_token.encode()).hexdigest()).first()
        if row is None or row.authorization_revision != locked.authorization_revision or not locked.is_usable(request):
            return False
        request.client = locked
        if not super().validate_refresh_token(refresh_token, locked, request, *args, **kwargs):
            return False
        return bool(eligible_grants(locked, request.user))

    def validate_bearer_token(self, token, scopes, request):
        if not super().validate_bearer_token(token, scopes, request):
            return False
        row = request.access_token
        application = row.application
        if (application is None or row.resource != [resource_uri()]
                or row.authorization_revision != application.authorization_revision
                or not application.is_usable(request)):
            return False
        if application.kind == 'delegated' and (row.user_id is None or not row.user.is_active or not row.user.is_staff):
            return False
        if application.kind == 'machine' and row.user_id is not None:
            return False
        return bool(eligible_grants(application, row.user))

    def get_claim_dict(self, request):
        if request.user is None:
            raise PermissionDenied('机器连接不具有人员身份。')
        subject, _ = PersonSubject.objects.get_or_create(user=request.user)
        return {'sub': str(subject.key)}
