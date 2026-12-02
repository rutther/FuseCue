from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.conf import settings

from sitecore.models import Site
from leads.models import LeadNotificationAttempt
from leads.rule_models import EmailRule, MailOwnership


class Command(BaseCommand):
    help = 'Assign future lead mail to the rule worker. New rules start switched off.'

    def add_arguments(self, parser):
        parser.add_argument('--site',required=True)

    @transaction.atomic
    def handle(self, *args, **options):
        site = Site.objects.select_for_update().get(code=options['site'],enabled=True)
        if MailOwnership.objects.filter(site=site).exists():
            self.stdout.write('Rule mail already installed.')
            return
        if LeadNotificationAttempt.objects.filter(submission__site=site, state__in=['claimed','handoff','unknown']).exists():
            raise CommandError('旧任务存在尚未核对的投递，请先完成核对。')
        MailOwnership.objects.create(site=site)
        for kind,name,subject in [('new','新线索通知','收到来自{公司}的新咨询'),
                                  ('overdue','超时跟进提醒','线索 #{线索编号} 仍待跟进')]:
            EmailRule.objects.create(site=site,name=name,kind=kind,subject=subject,
                delay_minutes=max(1,int(settings.SITEOS_LEAD_REMINDER_HOURS*60)),
                body='{姓名} · {公司}\n表单：{表单}\n\n{留言}\n\n查看线索：{详情链接}')
        self.stdout.write('Rule mail installed. Both rules are disabled.')
