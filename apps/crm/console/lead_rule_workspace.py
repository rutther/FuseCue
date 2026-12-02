import re
from uuid import uuid4

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.core.validators import validate_email
from django.db import DatabaseError, transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from leads.email_delivery import load_runtime_email_config
from leads.models import LeadFormDefinition
from leads.rule_mail import STATUS, TOKENS
from leads.rule_models import EmailRule, MailOwnership, RuleDelivery
from .access import primary_role_label
from .audit import record_audit
from .email_forms import SmtpSettingsForm
from .navigation import build_navigation


class RuleForm(forms.ModelForm):
    revision = forms.CharField(required=False, widget=forms.HiddenInput)
    delay_minutes = forms.IntegerField(min_value=1,max_value=525600,required=False,label='多久仍未跟进才提醒（分钟）')

    class Meta:
        model = EmailRule
        fields = ('name','kind','form','delay_minutes','recipients','subject','body','enabled')
        labels = dict(name='规则名称',kind='发生什么事',form='哪些表单',recipients='收件邮箱（多个地址用逗号分开）',
                      subject='邮件主题',body='邮件正文',enabled='开启这条提醒')
        widgets = {'recipients':forms.Textarea(attrs={'rows':2}), 'body':forms.Textarea(attrs={'rows':4})}

    def __init__(self, *args, site, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['form'].queryset = LeadFormDefinition.objects.filter(site=site).order_by('name')
        self.fields['form'].empty_label = '所有表单'
        self.initial['revision'] = self.instance.updated_at.isoformat() if self.instance.pk else ''

    def clean_recipients(self):
        values = {}
        for item in re.split(r'[,;，；\s]+', self.cleaned_data['recipients'].strip()):
            if item:
                validate_email(item)
                values.setdefault(item.casefold(),item)
        if len(values)>50:
            raise ValidationError('一条规则最多填写 50 个收件邮箱。')
        return '\n'.join(values.values())

    def clean(self):
        data = super().clean()
        if self.instance.pk and data.get('revision') != self.instance.updated_at.isoformat():
            raise ValidationError('规则已被其他管理员更新，请取消并重新打开。')
        if data.get('enabled') and not data.get('recipients'):
            self.add_error('recipients','开启提醒前请填写收件邮箱。')
        if data.get('kind') == 'overdue' and not data.get('delay_minutes'):
            self.add_error('delay_minutes','请输入等待的分钟数。')
        data['delay_minutes'] = data.get('delay_minutes') or 240
        for key in ('subject','body'):
            value = data.get(key,'')
            if len(value)>6000 or re.search(r'[{}]',re.sub(r'\{('+'|'.join(TOKENS)+r')\}', '', value)):
                self.add_error(key,'请使用下方列出的字段，正文最多 6000 字。')
        return data


class TestForm(forms.Form):
    recipient = forms.EmailField(label='测试收件邮箱')
    ticket = forms.UUIDField(widget=forms.HiddenInput)


def workspace(request, site, locale):
    from .views import preview_site_url
    home = reverse('console:system_email')
    panel = request.GET.get('panel','')
    method = request.method
    action = request.POST.get('action','') if method == 'POST' else ''
    rule_form = smtp = test = detail = None
    rules = EmailRule.objects.filter(site=site).select_related('form').order_by('pk')
    config = load_runtime_email_config()
    if panel == 'rule':
        with transaction.atomic():
            target = rules.select_for_update(of=('self',)) if method=='POST' else rules
            raw_id = request.GET.get('id')
            item = get_object_or_404(target,pk=raw_id if raw_id.isdecimal() else 0) if raw_id else EmailRule(site=site, kind='new',subject='收到来自{公司}的新咨询',body='{姓名} · {公司}\n{留言}\n\n查看线索：{详情链接}')
            rule_form = RuleForm(request.POST if method=='POST' else None,instance=item,site=site)
            if action=='save_rule' and rule_form.is_valid():
                rule = rule_form.save(commit=False)
                if rule_form.changed_data or not rule.pk:
                    rule.since = timezone.now()
                    rule.save()
                    record_audit(actor=request.user,action='lead_email_rule_saved',entity_table='lead_email_rule',entity_id=rule.pk,request=request)
                messages.success(request,'提醒规则已保存。')
                return redirect(home)
    elif panel=='account':
        smtp = SmtpSettingsForm(request.POST if method=='POST' else None,updated_by=request.user.get_username())
        if method=='GET' and not config.configured and not smtp.stored_settings:
            smtp.initial['host'] = ''
        if action=='save' and request.POST.get('clear_stored_config'):
            smtp.add_error(None,'如需清除配置，请点击“清除配置”。')
        if action in ('save','clear') and smtp.is_valid():
            try:
                with transaction.atomic():
                    # Account settings apply to all sites sharing this SMTP service.
                    list(MailOwnership.objects.select_for_update().order_by('site_id'))
                    before = load_runtime_email_config()
                    smtp.save()
                    if before.ready != load_runtime_email_config().ready:
                        MailOwnership.objects.all().update(mail_since=timezone.now())
                    record_audit(actor=request.user,action='smtp_configuration_updated',entity_table='admin_secret_store',entity_id=None,request=request)
                messages.success(request,'发件设置已保存。')
                return redirect(home)
            except (ValueError,DatabaseError):
                smtp.add_error(None,'保存失败，请检查服务器上的加密配置。')
    elif panel=='test':
        test = TestForm(request.POST if method=='POST' else None,initial={'ticket':uuid4()})
        if action=='send_test' and test.is_valid():
            if not config.configured:
                test.add_error(None,'请先配置可用的发件邮箱。')
            else:
                with transaction.atomic():
                    _, created = RuleDelivery.objects.get_or_create(site=site,test_ticket=test.cleaned_data['ticket'],
                        defaults=dict(recipient=test.cleaned_data['recipient'],subject='邮件提醒 · 发件测试',
                                      body='这是一封由后台管理员发起的测试邮件。',status='queued'))
                    if created:
                        record_audit(actor=request.user,action='smtp_test_queued',entity_table='lead_rule_delivery',entity_id=None,request=request)
                messages.success(request,'测试邮件已排队，可在发送记录中查看结果。')
                return redirect(home)
    elif panel=='record':
        pk = request.GET.get('id','')
        detail = get_object_or_404(RuleDelivery,site=site,pk=pk if pk.isdecimal() else 0)
        detail.label = STATUS[detail.status]
    logs = RuleDelivery.objects.filter(site=site).select_related('rule').order_by('-id')
    kind = request.GET.get('kind','')
    if kind in ('test','notice'):
        logs = logs.filter(rule__isnull=kind=='test')
    page = Paginator(logs,20).get_page(request.GET.get('page'))
    for row in page:
        row.label = STATUS[row.status]
    return render(request,'console/lead_rule_mail.html',dict(nav_items=build_navigation('system_email',request.user,plugin_site_id=site.pk),
        console_home_url=reverse('console:workbench'),console_role_label=primary_role_label(request.user),
        preview_site_url=preview_site_url(locale.locale_code,request=request), panel=panel, config=config,
        rules=rules, page=page,kind=kind,rule_form=rule_form,smtp=smtp,test=test,detail=detail,tokens=TOKENS,home=home))
