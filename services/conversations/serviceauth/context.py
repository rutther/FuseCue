"""Current person/connection/token intersection, rechecked by domain commands."""
from dataclasses import dataclass
from django.core.exceptions import PermissionDenied
from identity.access import PrincipalContext, context_for
from siteos_conversations.models import Inbox
from .config import resource_uri
from .models import AccessToken, Application, WorkspaceGrant
from .policy import valid_scopes, valid_inboxes


def checked_token(token):
    row = AccessToken.objects.select_related('application', 'user').filter(pk=token.pk).first()
    if (row is None or not row.is_valid() or row.resource != [resource_uri()]
            or row.application is None or not row.application.is_usable(None)
            or row.authorization_revision != row.application.authorization_revision):
        raise PermissionDenied('连接授权已撤销或过期。')
    return row


@dataclass(frozen=True)
class DelegatedContext(PrincipalContext):
    token_id: int
    grant_id: int
    authorization_revision: int

    def _current(self, *, lock=False):
        if lock:
            # Called from the domain write transaction. Policy updates lock the
            # application first too, so revocation and writes have one order.
            application_id = AccessToken.objects.filter(pk=self.token_id).values_list('application_id', flat=True).first()
            if application_id is None:
                raise PermissionDenied('连接授权已撤销。')
            Application.objects.select_for_update().get(pk=application_id)
        tokens = AccessToken.objects.select_for_update() if lock else AccessToken.objects
        token = tokens.filter(pk=self.token_id).first()
        if token is None:
            raise PermissionDenied('连接授权已撤销。')
        token = checked_token(token)
        grants = WorkspaceGrant.objects.select_for_update() if lock else WorkspaceGrant.objects
        grant = grants.filter(pk=self.grant_id, application_id=token.application_id,
                              workspace_id=self.site.pk, enabled=True, workspace__enabled=True).first()
        if (token.user_id != self.actor.pk or token.authorization_revision != self.authorization_revision
                or grant is None or not valid_scopes(grant.scopes, 'delegated')
                or not valid_inboxes(grant.all_inboxes, grant.inbox_ids)):
            raise PermissionDenied('当前连接范围已改变。')
        return token, grant

    def authorize(self, permission):
        super().authorize(permission)
        token, grant = self._current()
        if permission not in token.scopes or permission not in grant.scopes:
            raise PermissionDenied('此操作不在连接授权范围。')

    def authorize_write(self):
        self._current(lock=True)
        # The domain has already checked this action's token capability. The
        # legacy write fence additionally requires a local writer role, without
        # granting an assignment-only token permission to send message content.
        context_for(self.actor, self.site.pk).authorize('conversations.reply')

    def authorize_configuration_write(self):
        self._current(lock=True)

    def allowed_inbox_ids(self):
        _, grant = self._current()
        if grant.all_inboxes:
            return None
        return frozenset(Inbox.objects.filter(pk__in=grant.inbox_ids, site_id=self.site.pk,
                                              enabled=True).values_list('pk', flat=True))

    def authorize_scope(self, scope):
        token, grant = self._current()
        local = context_for(self.actor, self.site.pk)
        permission = {'events.read': 'conversations.manage', 'panels.read': 'conversations.read'}.get(scope)
        if scope not in token.scopes or scope not in grant.scopes or permission is None:
            raise PermissionDenied('此操作不在连接授权范围。')
        local.authorize(permission)


@dataclass(frozen=True)
class MachineContext:
    site: object
    token_id: int
    grant_id: int
    authorization_revision: int
    is_machine: bool = True
    actor: object = None

    def _current(self):
        token = AccessToken.objects.filter(pk=self.token_id).first()
        if token is None:
            raise PermissionDenied('机器连接已撤销。')
        token = checked_token(token)
        grant = WorkspaceGrant.objects.filter(pk=self.grant_id, application_id=token.application_id,
                    workspace_id=self.site.pk, enabled=True, workspace__enabled=True).first()
        if (token.user_id is not None or token.application.kind != 'machine'
                or token.authorization_revision != self.authorization_revision or grant is None
                or not valid_scopes(grant.scopes, 'machine') or not valid_inboxes(grant.all_inboxes, grant.inbox_ids)):
            raise PermissionDenied('机器连接范围已改变。')
        return token, grant

    def authorize_scope(self, scope):
        token, grant = self._current()
        if scope not in token.scopes or scope not in grant.scopes:
            raise PermissionDenied('机器连接没有此权限。')

    def allowed_inbox_ids(self):
        _, grant = self._current()
        return None if grant.all_inboxes else frozenset(Inbox.objects.filter(pk__in=grant.inbox_ids,
            site_id=self.site.pk, enabled=True).values_list('pk', flat=True))


def context_for_token(token, workspace_id, *, allow_machine=False):
    token = checked_token(token)
    grant = WorkspaceGrant.objects.filter(application=token.application, workspace_id=workspace_id,
                                           enabled=True, workspace__enabled=True).first()
    if grant is None or not valid_scopes(grant.scopes, token.application.kind) or not valid_inboxes(grant.all_inboxes, grant.inbox_ids):
        raise PermissionDenied('工作区不在连接授权范围。')
    if token.application.kind == 'machine':
        if not allow_machine or token.user_id is not None:
            raise PermissionDenied('此操作要求人员委托，机器连接不能代替人员。')
        return MachineContext(grant.workspace, token.pk, grant.pk, token.authorization_revision)
    if token.user_id is None:
        raise PermissionDenied('缺少人员身份。')
    base = context_for(token.user, workspace_id)
    permissions = base.permissions & frozenset(token.scopes) & frozenset(grant.scopes)
    if not grant.all_inboxes:
        permissions -= {'conversations.admin'}  # Limited-inbox clients cannot create a new scope.
    return DelegatedContext(base.actor, base.site, permissions, token.pk, grant.pk, token.authorization_revision)
