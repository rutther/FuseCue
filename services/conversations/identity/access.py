from dataclasses import dataclass
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from .models import Membership

SCOPES = {
    'viewer': frozenset(['conversations.read']),
    'agent': frozenset(['conversations.read', 'conversations.reply', 'conversations.assign']),
    'manager': frozenset(['conversations.read', 'conversations.reply', 'conversations.assign', 'conversations.manage']),
    'admin': frozenset(['conversations.read', 'conversations.reply', 'conversations.assign', 'conversations.manage', 'conversations.admin']),
}


@dataclass(frozen=True)
class PrincipalContext:
    actor: object
    site: object  # Existing domain contract name; actual model is local Workspace.
    permissions: frozenset

    def authorize(self, permission):
        current = Membership.objects.filter(user_id=self.actor.pk, workspace_id=self.site.pk,
                    user__is_active=True, user__is_staff=True, enabled=True, workspace__enabled=True).first()
        if current is None or permission not in self.permissions or permission not in SCOPES[current.role]:
            raise PermissionDenied('当前工作区授权已改变，请重新进入。')

    def eligible_users(self):
        return get_user_model().objects.filter(is_active=True, is_staff=True,
            membership__workspace_id=self.site.pk).distinct()

    def authorize_write(self):
        self.authorize('conversations.reply')

    def validate_member(self, user_id, enabled):
        rows = Membership.objects.filter(user_id=user_id, workspace_id=self.site.pk)
        if enabled:
            rows = rows.filter(enabled=True)
        if not rows.exists():
            raise PermissionDenied('账号没有当前工作区的有效成员资格。')


def context_for(user, workspace_id):
    actor = get_user_model().objects.filter(pk=user.pk, is_active=True, is_staff=True).first()
    if actor is None:
        raise PermissionDenied('账号不可用。')
    member = Membership.objects.select_related('workspace').filter(user=actor, workspace_id=workspace_id,
                                     enabled=True, workspace__enabled=True).first()
    if member is None:
        raise PermissionDenied('没有此工作区的访问权限。')
    return PrincipalContext(actor, member.workspace, SCOPES[member.role])
