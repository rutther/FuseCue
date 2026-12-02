"""Standard provider models plus service-owned identities and connection grants."""
import uuid
from urllib.parse import urlsplit
from django.conf import settings
from django.db import models
from oauth2_provider.models import (AbstractApplication, AbstractAccessToken, AbstractGrant,
                                   AbstractRefreshToken, AbstractIDToken)


class Application(AbstractApplication):
    key = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    kind = models.CharField(max_length=12, choices=[('delegated', '人员委托'), ('machine', '机器连接')])
    enabled = models.BooleanField(default=True)
    authorization_revision = models.PositiveIntegerField(default=1)

    def is_usable(self, request):
        expected = self.GRANT_AUTHORIZATION_CODE if self.kind == 'delegated' else self.GRANT_CLIENT_CREDENTIALS
        return (self.enabled and self.kind in ('delegated', 'machine') and self.hash_client_secret
                and not self.skip_authorization and self.authorization_grant_type == expected
                and (self.kind != 'machine' or self.client_type == self.CLIENT_CONFIDENTIAL))

    def redirect_uri_allowed(self, uri):
        try:
            parsed = urlsplit(uri)
            return (uri in self.redirect_uris.split() and parsed.scheme == 'https' and bool(parsed.hostname)
                    and parsed.username is None and parsed.password is None and not parsed.fragment
                    and not any(c.isspace() or ord(c) < 32 for c in uri))
        except (ValueError, TypeError):
            return False


class AccessToken(AbstractAccessToken):
    authorization_revision = models.PositiveIntegerField(default=0)


class RefreshToken(AbstractRefreshToken):
    authorization_revision = models.PositiveIntegerField(default=0)


class IDToken(AbstractIDToken):
    pass


class Grant(AbstractGrant):
    authorization_revision = models.PositiveIntegerField(default=0)


class PersonSubject(models.Model):
    key = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)


class WorkspaceGrant(models.Model):
    application = models.ForeignKey(Application, on_delete=models.PROTECT, related_name='workspace_grants')
    workspace = models.ForeignKey('identity.Workspace', on_delete=models.PROTECT)
    scopes = models.JSONField(default=list)
    all_inboxes = models.BooleanField(default=False)
    inbox_ids = models.JSONField(default=list)
    enabled = models.BooleanField(default=True)
    revision = models.PositiveIntegerField(default=1)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['application', 'workspace'], name='cv_oauth_workspace_grant')]
