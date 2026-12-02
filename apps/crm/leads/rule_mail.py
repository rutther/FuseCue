"""Evaluate committed lead events. Network delivery never runs in the lead transaction."""
from datetime import timedelta
import re
import smtplib

from django.conf import settings
from django.core.mail import EmailMessage
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from .email_delivery import build_email_connection, load_runtime_email_config
from .models import LeadSubmission
from .rule_models import EmailRule, LeadCreated, MailOwnership, RuleDelivery


TOKENS = ('姓名', '公司', '表单', '留言', '线索编号', '详情链接')
STATUS = {'queued':'等待发送', 'handoff':'正在交给邮件服务', 'accepted':'邮件服务已接受',
          'failed':'发送失败', 'unknown':'结果待核对', 'cancelled':'已取消', 'unconfigured':'未发送'}


def message_content(rule, lead):
    base = settings.SITEOS_ADMIN_PUBLIC_URL.rstrip('/')
    values = dict(zip(TOKENS, (lead.full_name, lead.company, lead.form.name, lead.message,
                               str(lead.pk), f'{base}/sales/leads/{lead.pk}/')))
    def substitute(text):
        return re.sub(r'\{([^{}]+)\}', lambda m: values.get(m[1]) or '未填写', text)
    return ' '.join(substitute(rule.subject).splitlines())[:240], substitute(rule.body)


def eligible(lead, rule):
    return (lead.site.enabled and rule.site_id == lead.site_id == lead.form.site_id
            and (not rule.form_id or rule.form_id == lead.form_id)
            and not lead.trashed_at and not (lead.config_json or {}).get('privacy_deleted')
            and (rule.kind == 'new' or lead.stage == 'new'))


@transaction.atomic
def evaluate_rule(rule_id, ready):
    rule = EmailRule.objects.select_for_update().filter(pk=rule_id, enabled=True).first()
    if not rule:
        return
    owner = MailOwnership.objects.get(site_id=rule.site_id)
    delay = timedelta(minutes=rule.delay_minutes if rule.kind == 'overdue' else 0)
    events = LeadCreated.objects.filter(submission__site_id=rule.site_id,
        happened_at__gte=max(owner.started_at, rule.since), happened_at__lte=timezone.now()-delay)
    if rule.form_id:
        events = events.filter(submission__form_id=rule.form_id)
    processed = RuleDelivery.objects.filter(rule=rule, submission_id=OuterRef('submission_id'))
    events = events.filter(~Exists(processed)).select_related(
        'submission__form','submission__site').select_for_update(of=('submission',))
    for event in events.order_by('happened_at','pk')[:200]:
        lead = event.submission
        status, reason = 'queued', ''
        if not eligible(lead, rule):
            status, reason = 'cancelled', '线索已处理或不可用。'
        elif not ready or event.happened_at + delay < owner.mail_since:
            status, reason = 'unconfigured', '提醒到期时业务发件未开启。'
        subject, body = message_content(rule, lead) if status == 'queued' else ('', '')
        RuleDelivery.objects.bulk_create([
            RuleDelivery(rule=rule, submission=lead, site_id=lead.site_id, recipient=recipient,
                         subject=subject, body=body, status=status, reason=reason)
            for recipient in rule.recipients.splitlines() if recipient
        ])


def deliver_one(delivery_id):
    if not settings.NEWCROWN_ALLOW_EXTERNAL_IO:
        return
    if transaction.get_connection().in_atomic_block:
        raise RuntimeError('SMTP handoff requires a committed claim')
    config = load_runtime_email_config()
    with transaction.atomic():
        row = RuleDelivery.objects.select_for_update(of=('self',)).select_related(
            'rule','submission__form','submission__site').filter(pk=delivery_id,status='queued').first()
        if not row:
            return
        if row.rule_id:
            owner = MailOwnership.objects.filter(site_id=row.site_id).first()
            if (not owner or not row.rule.enabled or not eligible(row.submission, row.rule)
                    or row.recipient not in row.rule.recipients.splitlines()
                    or row.created_at < max(owner.mail_since, row.rule.since)):
                row.status, row.reason = 'cancelled', '线索、规则或发件设置已变化。'
        can_send = config.ready if row.rule_id else config.configured
        if row.status == 'queued' and not can_send:
            row.status, row.reason = 'unconfigured', '请在后台连接发件邮箱并检查发件开关。'
        if row.status == 'queued':
            row.status = 'handoff'
        row.save(update_fields=['status','reason','updated_at'])
    if row.status != 'handoff':
        return
    try:
        message = EmailMessage(row.subject, row.body, config.from_email, [row.recipient],
                               connection=build_email_connection(config))
        sent = message.send(fail_silently=False)
        status, reason = ('accepted','') if sent else ('failed','邮件服务未接受邮件。')
    except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPAuthenticationError,
            smtplib.SMTPDataError) as exc:
        status, reason = 'failed', f'邮件服务明确拒绝此次发送（{type(exc).__name__}）。'
    except Exception as exc:
        status, reason = 'unknown', f'未取得邮件服务回执（{type(exc).__name__}），请核对后处理。'
    with transaction.atomic():
        RuleDelivery.objects.filter(pk=row.pk, status='handoff').update(status=status,reason=reason,updated_at=timezone.now())
        if row.rule_id and status == 'accepted':
            lead = LeadSubmission.objects.filter(pk=row.submission_id)
            if row.rule.kind == 'new':
                lead.update(notification_status='sent',notification_error='', notified_at=timezone.now())
            else:
                lead.update(reminder_sent_at=timezone.now())


def process_mail():
    if not settings.NEWCROWN_ALLOW_EXTERNAL_IO:
        return
    ready = load_runtime_email_config().ready
    RuleDelivery.objects.filter(status='handoff',updated_at__lt=timezone.now()-timedelta(minutes=10)).update(
        status='unknown', reason='发送中断，回执待核对。', updated_at=timezone.now())
    for rule_id in EmailRule.objects.filter(enabled=True,site_id__in=MailOwnership.objects.values('site_id')).values_list('pk',flat=True):
        evaluate_rule(rule_id, ready)
    for pk in list(RuleDelivery.objects.filter(status='queued').order_by('pk').values_list('pk',flat=True)[:200]):
        deliver_one(pk)
