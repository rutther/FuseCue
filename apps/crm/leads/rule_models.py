from django.db import connection, models
from django.utils import timezone


class LeadCreated(models.Model):
    submission = models.OneToOneField('leads.LeadSubmission', primary_key=True, on_delete=models.DO_NOTHING)
    happened_at = models.DateTimeField(default=timezone.now)

    class Meta:
        managed = False
        db_table = 'lead_created_event'


class MailOwnership(models.Model):
    site = models.OneToOneField('sitecore.Site', primary_key=True, on_delete=models.DO_NOTHING)
    started_at = models.DateTimeField(default=timezone.now)
    mail_since = models.DateTimeField(default=timezone.now)

    class Meta:
        managed = False
        db_table = 'lead_mail_ownership'


class EmailRule(models.Model):
    site = models.ForeignKey('sitecore.Site', on_delete=models.DO_NOTHING)
    form = models.ForeignKey('leads.LeadFormDefinition', blank=True, null=True, on_delete=models.DO_NOTHING)
    name = models.CharField(max_length=120)
    kind = models.CharField(max_length=12, choices=[('new','收到新线索'), ('overdue','线索超时未跟进')])
    delay_minutes = models.PositiveIntegerField(default=240)
    recipients = models.TextField(blank=True)
    subject = models.CharField(max_length=240)
    body = models.TextField()
    enabled = models.BooleanField(default=False)
    since = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        managed = False
        db_table = 'lead_email_rule'


class RuleDelivery(models.Model):
    site = models.ForeignKey('sitecore.Site', on_delete=models.DO_NOTHING)
    rule = models.ForeignKey(EmailRule, null=True, on_delete=models.DO_NOTHING)
    submission = models.ForeignKey('leads.LeadSubmission', null=True, on_delete=models.DO_NOTHING)
    recipient = models.EmailField()
    test_ticket = models.UUIDField(null=True)
    subject = models.CharField(max_length=240, blank=True)
    body = models.TextField(blank=True)
    status = models.CharField(max_length=16)
    reason = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        managed = False
        db_table = 'lead_rule_delivery'
        unique_together = [('rule','submission','recipient')]


def rules_own_site(site_id):
    # The durable event capture trigger is installed by the PostgreSQL SQL chain.
    return connection.vendor == 'postgresql' and MailOwnership.objects.filter(site_id=site_id).exists()
