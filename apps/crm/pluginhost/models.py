"""Host-owned lifecycle metadata, separate from plugin-owned business tables."""
import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q


class PluginArtifact(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    plugin_id = models.CharField(max_length=100)
    version = models.CharField(max_length=100)
    package_sha256 = models.CharField(max_length=64, unique=True)
    publisher_key_id = models.CharField(max_length=80)
    manifest = models.JSONField()
    storage_key = models.CharField(max_length=80, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['plugin_id', 'version'], name='plugin_artifact_version_unique')]


class RuntimeGeneration(models.Model):
    class Status(models.TextChoices):
        STAGING = 'staging', '暂存'
        READY = 'ready', '待切换'
        ACTIVE = 'active', '运行中'
        RETIRED = 'retired', '已退役'
        FAILED = 'failed', '失败'

    parent = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT)
    artifact_map = models.JSONField(default=dict)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.STAGING)
    created_at = models.DateTimeField(auto_now_add=True)
    activated_at = models.DateTimeField(null=True, blank=True)
    manifest_sha256 = models.CharField(max_length=64, blank=True)
    migrated_at = models.DateTimeField(null=True, blank=True)
    health_checked_at = models.DateTimeField(null=True, blank=True)
    migration_plan = models.JSONField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(status__in=['staging', 'ready', 'active', 'retired', 'failed']), name='plugin_generation_status_valid'),
            models.UniqueConstraint(fields=['status'], condition=Q(status='active'), name='plugin_one_active_generation'),
        ]


class PluginInstallation(models.Model):
    plugin_id = models.CharField(primary_key=True, max_length=100)
    artifact = models.ForeignKey(PluginArtifact, null=True, blank=True, on_delete=models.PROTECT)
    data_schema = models.PositiveIntegerField(default=0)
    revision = models.PositiveBigIntegerField(default=0)
    installed_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    # A null artifact means uninstalled, with retained schema/data identity.


class PluginSiteState(models.Model):
    site = models.ForeignKey('sitecore.Site', on_delete=models.PROTECT)
    installation = models.ForeignKey(PluginInstallation, on_delete=models.PROTECT)
    enabled = models.BooleanField(default=False)
    revision = models.PositiveBigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['site', 'installation'], name='plugin_site_state_unique')]


class PluginOperation(models.Model):
    class Status(models.TextChoices):
        QUEUED = 'queued', '已排队'
        RUNNING = 'running', '执行中'
        SUCCEEDED = 'succeeded', '成功'
        FAILED = 'failed', '失败'
        NEEDS_RECOVERY = 'needs_recovery', '需要恢复'

    class Action(models.TextChoices):
        INSTALL = 'install', '安装'
        UPGRADE = 'upgrade', '升级'
        ROLLBACK = 'rollback', '兼容回退'
        UNINSTALL = 'uninstall', '保留数据卸载'
        ENABLE = 'enable', '站点启用'
        DISABLE = 'disable', '站点停用'
        RECOVER = 'recover', '恢复'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    action = models.CharField(max_length=16, choices=Action.choices)
    plugin_id = models.CharField(max_length=100)
    site = models.ForeignKey('sitecore.Site', null=True, blank=True, on_delete=models.PROTECT)
    artifact = models.ForeignKey(PluginArtifact, null=True, blank=True, on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    recovery_actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    target_generation = models.ForeignKey(RuntimeGeneration, null=True, blank=True, on_delete=models.PROTECT)
    scope = models.CharField(max_length=100)
    idempotency_key = models.CharField(max_length=100)
    request_sha256 = models.CharField(max_length=64)
    expected_revision = models.PositiveBigIntegerField()
    status = models.CharField(max_length=24, choices=Status.choices, default=Status.QUEUED)
    phase = models.CharField(max_length=24, default='queued')
    error_code = models.CharField(max_length=64, blank=True)
    lease_token = models.UUIDField(null=True, blank=True)
    lease_epoch = models.PositiveBigIntegerField(default=0)
    worker_id = models.CharField(max_length=100, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        permissions = [
            ('manage_deployment_plugins', '管理部署级插件代码与迁移'),
            ('manage_site_plugins', '管理授权站点的插件启停'),
        ]
        constraints = [
            models.UniqueConstraint(fields=['scope', 'idempotency_key'], name='plugin_operation_idempotent'),
            models.CheckConstraint(
                condition=Q(status__in=['queued', 'running', 'succeeded', 'failed', 'needs_recovery']), name='plugin_operation_status_valid'),
            models.CheckConstraint(
                condition=(Q(status='running', lease_token__isnull=False, lease_expires_at__isnull=False, lease_epoch__gt=0)
                           | (~Q(status='running') & Q(lease_token__isnull=True, lease_expires_at__isnull=True))),
                name='plugin_operation_lease_valid'),
            models.CheckConstraint(
                condition=(Q(action__in=['enable', 'disable'], site__isnull=False)
                           | Q(action__in=['install', 'upgrade', 'rollback', 'uninstall', 'recover'], site__isnull=True)),
                name='plugin_operation_scope_valid'),
            models.CheckConstraint(
                condition=(Q(action__in=['install', 'upgrade', 'rollback'], artifact__isnull=False)
                           | Q(action__in=['uninstall', 'enable', 'disable', 'recover'], artifact__isnull=True)),
                name='plugin_operation_artifact_valid'),
        ]
        indexes = [models.Index(fields=['status', 'created_at'], name='plugin_operation_queue')]


class PluginControl(models.Model):
    key = models.CharField(primary_key=True, max_length=24, default='deployment', editable=False)
    revision = models.PositiveBigIntegerField(default=0)
    active_generation = models.ForeignKey(RuntimeGeneration, null=True, blank=True, on_delete=models.PROTECT)
    busy_operation = models.OneToOneField(PluginOperation, null=True, blank=True, on_delete=models.PROTECT)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(key='deployment'), name='plugin_control_singleton')]


class PluginOperationEvent(models.Model):
    operation = models.ForeignKey(PluginOperation, on_delete=models.PROTECT, related_name='events')
    epoch = models.PositiveBigIntegerField(default=0)
    phase = models.CharField(max_length=24)
    code = models.CharField(max_length=64)
    actor_id_snapshot = models.BigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['id']


class PluginRecoveryRequest(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    operation = models.ForeignKey(PluginOperation, on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    idempotency_key = models.CharField(max_length=100, unique=True)
    request_sha256 = models.CharField(max_length=64)
    expected_revision = models.PositiveBigIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    consumed_at = models.DateTimeField(null=True, blank=True)
    superseded_at = models.DateTimeField(null=True, blank=True)


class PluginExecutorHeartbeat(models.Model):
    key = models.CharField(primary_key=True, max_length=24, default='deployment')
    worker_id = models.CharField(max_length=100)
    last_seen = models.DateTimeField()
    mode = models.CharField(max_length=16, choices=[('idle', '待命'), ('running', '执行中'), ('draining', '维护中')], default='idle')
    operation = models.ForeignKey(PluginOperation, null=True, blank=True, on_delete=models.PROTECT)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(key='deployment'), name='plugin_executor_singleton')]


class PluginAppliedMigration(models.Model):
    app_label = models.CharField(max_length=100)
    name = models.CharField(max_length=160)
    plugin_id = models.CharField(max_length=100)
    file_sha256 = models.CharField(max_length=64)
    first_generation = models.ForeignKey(RuntimeGeneration, on_delete=models.PROTECT)
    applied_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['app_label', 'name'], name='plugin_applied_migration_unique')]


class PluginAccessGrant(models.Model):
    site = models.ForeignKey('sitecore.Site', on_delete=models.PROTECT)
    installation = models.ForeignKey(PluginInstallation, on_delete=models.PROTECT)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE)
    group = models.ForeignKey('auth.Group', null=True, blank=True, on_delete=models.CASCADE)
    permissions = models.JSONField(default=list)
    enabled = models.BooleanField(default=True)
    revision = models.PositiveBigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=(Q(user__isnull=False, group__isnull=True)
                                              | Q(user__isnull=True, group__isnull=False)), name='plugin_grant_one_principal'),
            models.UniqueConstraint(fields=['site', 'installation', 'user'], condition=Q(user__isnull=False), name='plugin_grant_unique_user'),
            models.UniqueConstraint(fields=['site', 'installation', 'group'], condition=Q(group__isnull=False), name='plugin_grant_unique_group'),
        ]


class ServiceConnection(models.Model):
    """Host connection metadata only; never a FK into the remote service DB."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    installation = models.ForeignKey(PluginInstallation, on_delete=models.PROTECT)
    site = models.ForeignKey('sitecore.Site', on_delete=models.PROTECT)
    label = models.CharField(max_length=120)
    origin = models.CharField(max_length=1000)
    callback_uri = models.CharField(max_length=1000)
    client_id = models.CharField(max_length=255)
    client_secret_cipher = models.BinaryField()
    scopes = models.JSONField(default=list)
    enabled = models.BooleanField(default=True)
    revision = models.PositiveBigIntegerField(default=1)
    remote_instance_key = models.UUIDField(null=True, blank=True)
    remote_workspace_id = models.PositiveBigIntegerField(null=True, blank=True)
    remote_workspace_key = models.UUIDField(null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class ServiceAuthorizationAttempt(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    connection = models.ForeignKey(ServiceConnection, on_delete=models.PROTECT)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    connection_revision = models.PositiveBigIntegerField()
    state_digest = models.CharField(max_length=64, unique=True)
    session_digest = models.CharField(max_length=64)
    payload_cipher = models.BinaryField()
    expires_at = models.DateTimeField()
    consumed_at = models.DateTimeField(null=True, blank=True)
    outcome = models.CharField(max_length=16, default='pending')
    created_at = models.DateTimeField(auto_now_add=True)


class ServiceDelegation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    connection = models.ForeignKey(ServiceConnection, on_delete=models.PROTECT)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    subject = models.CharField(max_length=255)
    connection_revision = models.PositiveBigIntegerField()
    tokens_cipher = models.BinaryField(null=True)
    expires_at = models.DateTimeField(null=True)
    state = models.CharField(max_length=16, default='active')
    refresh_lease = models.UUIDField(null=True)
    refresh_started_at = models.DateTimeField(null=True)
    revision = models.PositiveBigIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['connection', 'user'], name='service_delegation_person'),
            models.CheckConstraint(condition=Q(state__in=['active', 'refreshing', 'reauthorize', 'revoked']),
                                   name='service_delegation_state'),
            models.CheckConstraint(condition=(Q(state='refreshing', refresh_lease__isnull=False, refresh_started_at__isnull=False)
                | (~Q(state='refreshing') & Q(refresh_lease__isnull=True, refresh_started_at__isnull=True))),
                                   name='service_delegation_refresh_lease')]


class ServiceRevocation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    connection = models.ForeignKey(ServiceConnection, on_delete=models.PROTECT)
    payload_cipher = models.BinaryField()
    state = models.CharField(max_length=16, default='queued')
    lease = models.UUIDField(null=True)
    started_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(state__in=['queued', 'running', 'done']), name='service_revoke_state')]


class ServiceMaintenanceSession(models.Model):
    """Main-system login to a separate Root maintenance scope, no credentials."""
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    target_key = models.CharField(max_length=64)
    target_instance = models.CharField(max_length=120)
    installation_id = models.UUIDField()
    login_digest = models.CharField(max_length=64)
    actor_hint = models.CharField(max_length=64)
    session_hint = models.CharField(max_length=64)
    epoch = models.PositiveBigIntegerField(default=0)
    state = models.CharField(max_length=16, default='open')
    grant_id = models.UUIDField(null=True)
    actor_digest = models.CharField(max_length=64, default='')
    root_session_digest = models.CharField(max_length=64, default='')
    ticket_hash = models.CharField(max_length=64, default='')
    revoke_close = models.BooleanField(default=False, db_default=False)
    revoke_attempts = models.PositiveIntegerField(default=0, db_default=0)
    revoke_after = models.DateTimeField(null=True, blank=True)
    revoke_error = models.CharField(max_length=48, default='', db_default='', blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['actor','target_key','target_instance','installation_id','login_digest'],
                name='service_maintenance_session_identity'),
            models.CheckConstraint(condition=Q(state__in=['open','revoking','closed']), name='service_maintenance_session_state')]


class ServiceMaintenanceTicket(models.Model):
    session = models.ForeignKey(ServiceMaintenanceSession, on_delete=models.PROTECT)
    ticket_hash = models.CharField(max_length=64)
    epoch = models.PositiveBigIntegerField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['session','ticket_hash'], name='service_maintenance_ticket_identity')]


class ServiceInstallRequest(models.Model):
    """Website journal only; initialization passwords never enter this table."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    target_key = models.CharField(max_length=64)
    target_instance = models.CharField(max_length=120)
    request_key = models.CharField(max_length=100, unique=True)
    plan = models.JSONField()
    plan_sha256 = models.CharField(max_length=64)
    state = models.CharField(max_length=20, default='prepared')
    remote_id = models.UUIDField(null=True)
    remote_status = models.CharField(max_length=30, default='')
    remote_phase = models.CharField(max_length=30, default='')
    remote_error = models.CharField(max_length=50, default='')
    lease = models.UUIDField(null=True)
    started_at = models.DateTimeField(null=True)
    revision = models.PositiveBigIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(state__in=[
            'prepared','submitting','unknown','accepted','succeeded','needs_recovery','failed']),name='service_install_request_state'),
            models.CheckConstraint(condition=Q(state='submitting',lease__isnull=False,started_at__isnull=False)
                | (~Q(state='submitting') & Q(lease__isnull=True,started_at__isnull=True)),name='service_install_request_lease'),
            models.UniqueConstraint(fields=['target_key','target_instance','remote_id'],name='service_install_remote_unique')]
