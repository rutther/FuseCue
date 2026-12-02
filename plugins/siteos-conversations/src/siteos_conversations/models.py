"""Plugin-owned data. No sales, marketing or concrete channel model imports."""
import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q

WORKSPACE_MODEL = getattr(settings, 'CONVERSATIONS_WORKSPACE_MODEL', 'sitecore.Site')


class Inbox(models.Model):
    site = models.ForeignKey(WORKSPACE_MODEL, on_delete=models.PROTECT)
    name = models.CharField(max_length=120)
    enabled = models.BooleanField(default=True)
    revision = models.PositiveBigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'conversation_inbox'
        constraints = [models.UniqueConstraint(fields=['site', 'name'], name='conv_inbox_site_name')]


class InboxMember(models.Model):
    inbox = models.ForeignKey(Inbox, on_delete=models.PROTECT, related_name='members')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    role = models.CharField(max_length=16, choices=[('viewer', '只读'), ('agent', '成员'), ('manager', '管理')])
    enabled = models.BooleanField(default=True)

    class Meta:
        db_table = 'conversation_inbox_member'
        constraints = [models.UniqueConstraint(fields=['inbox', 'user'], name='conv_inbox_member_user'),
                       models.CheckConstraint(condition=Q(role__in=['viewer', 'agent', 'manager']), name='conv_inbox_member_role')]


class Connection(models.Model):
    site = models.ForeignKey(WORKSPACE_MODEL, on_delete=models.PROTECT)
    label = models.CharField(max_length=120)
    provider = models.CharField(max_length=80)
    credential_ref = models.CharField(max_length=240, blank=True)
    revision = models.PositiveBigIntegerField(default=0)
    enabled = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'conversation_connection'


class ChannelAccount(models.Model):
    account_key = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    inbox = models.ForeignKey(Inbox, on_delete=models.PROTECT, related_name='accounts')
    name = models.CharField(max_length=120)
    channel = models.CharField(max_length=80)
    external_account_id = models.CharField(max_length=255, blank=True)
    display_identity = models.CharField(max_length=120, blank=True)
    active_binding = models.ForeignKey('AccountBinding', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    state = models.CharField(max_length=16, default='draft', choices=[('draft', '草稿'), ('ready', '可用'), ('paused', '暂停')])
    receive_enabled = models.BooleanField(default=False)
    send_enabled = models.BooleanField(default=False)
    revision = models.PositiveBigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'conversation_account'
        constraints = [models.CheckConstraint(condition=Q(state__in=['draft', 'ready', 'paused']), name='conv_account_state')]


class AccountBinding(models.Model):
    account = models.ForeignKey(ChannelAccount, on_delete=models.PROTECT, related_name='bindings')
    connection = models.ForeignKey(Connection, on_delete=models.PROTECT, related_name='bindings')
    sequence = models.PositiveIntegerField()
    provider_scope = models.CharField(max_length=255)
    configuration = models.JSONField(default=dict)
    credential_ref = models.CharField(max_length=240, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    retired_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'conversation_account_binding'
        constraints = [models.UniqueConstraint(fields=['account', 'sequence'], name='conv_binding_sequence'),
                       models.UniqueConstraint(fields=['connection', 'provider_scope'], condition=Q(retired_at__isnull=True), name='conv_live_provider_scope'),
                       models.CheckConstraint(condition=Q(sequence__gt=0), name='conv_binding_sequence_positive')]


class Conversation(models.Model):
    account = models.ForeignKey(ChannelAccount, on_delete=models.PROTECT, related_name='conversations')
    external_contact_id = models.CharField(max_length=255)
    display_name = models.CharField(max_length=200, blank=True)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True)
    status = models.CharField(max_length=12, default='open')
    privacy_state = models.CharField(max_length=12, default='active')
    privacy_revision = models.PositiveBigIntegerField(default=0)
    opted_out_at = models.DateTimeField(null=True, blank=True)
    unread_count = models.PositiveIntegerField(default=0)
    reply_due = models.BooleanField(default=False)
    last_message_at = models.DateTimeField(null=True, blank=True)
    last_inbound_at = models.DateTimeField(null=True, blank=True)
    last_message_preview = models.CharField(max_length=200, blank=True)
    revision = models.PositiveBigIntegerField(default=0)
    metadata = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'conversation_thread'
        constraints = [models.UniqueConstraint(fields=['account', 'external_contact_id'], name='conv_thread_contact_scope'),
                       models.CheckConstraint(condition=Q(status__in=['open', 'closed']), name='conv_thread_status'),
                       models.CheckConstraint(condition=Q(privacy_state__in=['active', 'restricted', 'erased']), name='conv_thread_privacy')]
        indexes = [models.Index(fields=['account', '-last_message_at', '-id'], name='conv_thread_queue')]


class ContactIdentity(models.Model):
    account = models.ForeignKey(ChannelAccount, on_delete=models.PROTECT)
    conversation = models.ForeignKey(Conversation, on_delete=models.PROTECT, related_name='identities')
    kind = models.CharField(max_length=32)
    value = models.CharField(max_length=255)
    valid_from = models.DateTimeField()
    valid_until = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'conversation_contact_identity'
        constraints = [models.UniqueConstraint(fields=['account', 'kind', 'value'], condition=Q(valid_until__isnull=True), name='conv_current_contact_identity'),
                       models.CheckConstraint(condition=Q(valid_until__isnull=True) | Q(valid_until__gte=models.F('valid_from')), name='conv_identity_time_order')]


class InboundReceipt(models.Model):
    binding = models.ForeignKey(AccountBinding, on_delete=models.PROTECT)
    external_event_id = models.CharField(max_length=255)
    kind = models.CharField(max_length=80)
    received_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    result_key = models.CharField(max_length=80, blank=True)
    source_sha256 = models.CharField(max_length=64)

    class Meta:
        db_table = 'conversation_inbound_receipt'
        constraints = [models.UniqueConstraint(fields=['binding', 'external_event_id', 'kind'], name='conv_inbound_receipt_unique')]


class Message(models.Model):
    message_key = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    conversation = models.ForeignKey(Conversation, on_delete=models.PROTECT, related_name='messages')
    binding = models.ForeignKey(AccountBinding, on_delete=models.PROTECT, null=True, blank=True)
    inbound_receipt = models.OneToOneField(InboundReceipt, on_delete=models.PROTECT, null=True, blank=True)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True)
    direction = models.CharField(max_length=12)
    kind = models.CharField(max_length=32, default='text')
    body = models.TextField(blank=True)
    state = models.CharField(max_length=16)
    identity_snapshot = models.JSONField(default=dict)
    parameters = models.JSONField(default=dict)
    occurred_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'conversation_message'
        constraints = [models.CheckConstraint(condition=Q(direction__in=['inbound', 'outbound', 'internal']), name='conv_message_direction'),
                       models.CheckConstraint(condition=Q(state__in=['received', 'queued', 'sending', 'sent', 'delivered', 'read', 'failed', 'unknown', 'note', 'cancelled']), name='conv_message_state')]
        indexes = [models.Index(fields=['conversation', 'occurred_at', 'id'], name='conv_message_timeline')]


class CommandReceipt(models.Model):
    conversation = models.ForeignKey(Conversation, on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    key = models.CharField(max_length=100)
    command = models.CharField(max_length=80)
    payload_sha256 = models.CharField(max_length=64)
    result = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'conversation_command_receipt'
        constraints = [models.UniqueConstraint(fields=['conversation', 'actor', 'key'], name='conv_command_idempotency')]


class ConfigurationReceipt(models.Model):
    site = models.ForeignKey(WORKSPACE_MODEL, on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    key = models.CharField(max_length=100)
    command = models.CharField(max_length=80)
    payload_sha256 = models.CharField(max_length=64)
    result = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'conversation_configuration_receipt'
        constraints = [models.UniqueConstraint(fields=['site', 'actor', 'key'], name='conv_configuration_idempotency')]


class DeliveryAttempt(models.Model):
    message = models.ForeignKey(Message, on_delete=models.PROTECT, related_name='attempts')
    binding = models.ForeignKey(AccountBinding, on_delete=models.PROTECT)
    epoch = models.PositiveBigIntegerField(default=1)
    claim_token = models.UUIDField(null=True, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=16, default='queued')
    external_message_id = models.CharField(max_length=255, blank=True)
    error_code = models.CharField(max_length=80, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'conversation_delivery_attempt'
        constraints = [models.UniqueConstraint(fields=['message', 'epoch'], name='conv_delivery_attempt_epoch'),
                       models.UniqueConstraint(fields=['binding', 'external_message_id'], condition=~Q(external_message_id=''), name='conv_delivery_external_id'),
                       models.CheckConstraint(condition=Q(status__in=['queued', 'claimed', 'accepted', 'rejected', 'unknown', 'cancelled']), name='conv_delivery_status')]


class Attachment(models.Model):
    message = models.ForeignKey(Message, on_delete=models.PROTECT, related_name='attachments')
    filename = models.CharField(max_length=255)
    content_type = models.CharField(max_length=120)
    storage_ref = models.CharField(max_length=240, blank=True)
    external_media_id = models.CharField(max_length=255, blank=True)
    sha256 = models.CharField(max_length=64, blank=True)
    size_bytes = models.PositiveBigIntegerField(default=0)
    status = models.CharField(max_length=24, default='pending')
    retired_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'conversation_attachment'
        constraints = [models.CheckConstraint(condition=Q(status__in=['pending', 'downloading', 'ready', 'retired', 'cleanup_pending', 'deleted']), name='conv_attachment_status')]


class Event(models.Model):
    event_key = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    site = models.ForeignKey(WORKSPACE_MODEL, on_delete=models.PROTECT)
    conversation = models.ForeignKey(Conversation, on_delete=models.PROTECT, null=True, blank=True)
    event_type = models.CharField(max_length=100)
    schema_version = models.PositiveIntegerField(default=1)
    payload = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'conversation_event'


class EventPublication(models.Model):
    """Cursor assigned only after the source transaction is visible/committed."""
    event = models.OneToOneField(Event, on_delete=models.PROTECT, related_name='publication')

    class Meta:
        db_table = 'conversation_event_publication'
