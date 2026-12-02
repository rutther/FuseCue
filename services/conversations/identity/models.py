"""Service-owned identity. External identities never imply membership."""
import uuid
from django.conf import settings
from django.db import models
from django.db.models import Q


class Workspace(models.Model):
    key = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=120, unique=True)
    enabled = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)


class Membership(models.Model):
    workspace = models.ForeignKey(Workspace, on_delete=models.PROTECT)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    role = models.CharField(max_length=16, choices=[('viewer', '只读'), ('agent', '成员'), ('manager', '管理'), ('admin', '管理员')])
    enabled = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['workspace', 'user'], name='service_workspace_member'),
                       models.CheckConstraint(condition=Q(role__in=['viewer', 'agent', 'manager', 'admin']), name='service_member_role')]


class ChannelCredential(models.Model):
    """Immutable provider credential; ciphertext is bound to its workspace and ID."""
    key = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(Workspace, on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    operation_key = models.CharField(max_length=100)
    provider = models.CharField(max_length=32)
    sealed = models.BinaryField()
    enabled = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['workspace', 'actor', 'operation_key'],
                                             name='service_channel_credential_command')]


class ChannelWebhookReceipt(models.Model):
    key = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    binding = models.ForeignKey('siteos_conversations.AccountBinding', on_delete=models.PROTECT)
    digest = models.CharField(max_length=64)
    kind = models.CharField(max_length=40)
    sealed = models.BinaryField()
    state = models.CharField(max_length=16, default='pending')
    error_code = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['binding', 'digest'], name='service_webhook_digest'),
            models.CheckConstraint(condition=Q(state__in=['pending', 'processed', 'attention', 'suppressed']),
                                   name='service_webhook_state')]
        indexes = [models.Index(fields=['state', 'created_at'], name='service_webhook_pending')]


class ChannelMediaReference(models.Model):
    attachment = models.OneToOneField('siteos_conversations.Attachment', on_delete=models.PROTECT, primary_key=True)
    sealed = models.BinaryField()


class ChannelTemplate(models.Model):
    binding = models.ForeignKey('siteos_conversations.AccountBinding', on_delete=models.PROTECT)
    waba_id = models.CharField(max_length=40)
    name = models.CharField(max_length=512)
    language = models.CharField(max_length=20)
    category = models.CharField(max_length=40)
    status = models.CharField(max_length=40)
    components_json = models.JSONField(default=list)
    definition_digest = models.CharField(max_length=64)
    synced_at = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['binding', 'name', 'language'], name='channel_template_binding_name_lang')]


class ExternalIdentity(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    issuer = models.URLField(max_length=500)
    subject = models.CharField(max_length=255)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['issuer', 'subject'], name='service_external_identity')]


class ServiceInstallation(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    operation_id = models.UUIDField(unique=True)
    instance_id = models.CharField(max_length=100, unique=True)
    release_digest = models.CharField(max_length=64)
    fingerprint = models.CharField(max_length=64)
    workspace = models.ForeignKey(Workspace, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(id=1), name='service_install_singleton')]


class MediaVolume(models.Model):
    """One approved private filesystem, shared admission lock across workers."""
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    root_path = models.TextField()
    device = models.PositiveBigIntegerField()
    inode = models.CharField(max_length=80)
    reserved_bytes = models.PositiveBigIntegerField(default=0)
    reserved_files = models.PositiveBigIntegerField(default=0)
    maintenance_id = models.UUIDField(null=True, blank=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(id=1), name='service_media_singleton')]


class MediaQuota(models.Model):
    workspace = models.OneToOneField(Workspace, primary_key=True, on_delete=models.PROTECT)
    limit_bytes = models.PositiveBigIntegerField()
    used_bytes = models.PositiveBigIntegerField(default=0)
    reserved_bytes = models.PositiveBigIntegerField(default=0)


class MediaUpload(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(Workspace, on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    attachment = models.OneToOneField('siteos_conversations.Attachment', on_delete=models.PROTECT)
    key = models.CharField(max_length=100)
    fingerprint = models.CharField(max_length=64)
    state = models.CharField(max_length=12, default='reserved')
    failure_code = models.CharField(max_length=40, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['workspace', 'actor', 'key'], name='service_media_upload_key'),
            models.CheckConstraint(condition=Q(state__in=['reserved', 'writing', 'ready', 'failed']),
                                   name='service_media_upload_state')]
