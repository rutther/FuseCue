"""Standalone channel configuration UI; raw credentials are write-only."""
import uuid
from django import forms
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import redirect
from django.urls import reverse
from siteos_conversations import api, views
from siteos_conversations.models import ChannelAccount
from . import channel_accounts


class AccountForm(forms.Form):
    name = forms.CharField(label='账号名称', max_length=120)
    inbox = forms.ModelChoiceField(label='收件范围', queryset=None)
    provider = forms.ChoiceField(label='接入方式', choices=[('meta', 'Meta Cloud API'), ('ycloud', 'YCloud')])
    provider_scope = forms.CharField(label='号码标识', max_length=40,
        help_text='Meta 填 Phone Number ID；YCloud 填带国家代码的号码，例如 +15550000001。')
    display_identity = forms.CharField(label='显示号码或备注', max_length=120, required=False)
    api_version = forms.CharField(label='Meta API 版本', max_length=12, required=False,
        help_text='按平台已配置版本填写，例如 v24.0；YCloud 留空。')
    token = forms.CharField(label='Meta Access Token', max_length=8192, required=False,
                           widget=forms.PasswordInput(render_value=False))
    app_secret = forms.CharField(label='Meta App Secret', max_length=8192, required=False,
                                widget=forms.PasswordInput(render_value=False))
    verify_token = forms.CharField(label='Meta Webhook 验证口令', max_length=8192, required=False,
                                  widget=forms.PasswordInput(render_value=False))
    api_key = forms.CharField(label='YCloud API Key', max_length=8192, required=False,
                             widget=forms.PasswordInput(render_value=False))
    webhook_secret = forms.CharField(label='YCloud Webhook Secret', max_length=8192, required=False,
                                    widget=forms.PasswordInput(render_value=False))
    idempotency_key = forms.CharField(widget=forms.HiddenInput, max_length=100)

    def __init__(self, *args, inboxes, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['inbox'].queryset = inboxes
        self.fields['inbox'].label_from_instance = lambda item: item.name
        for name in ('token', 'app_secret', 'verify_token', 'api_key', 'webhook_secret'):
            self.fields[name].widget.attrs['autocomplete'] = 'new-password'

    def clean(self):
        values = super().clean()
        fields = ('token', 'app_secret', 'verify_token', 'api_version') if values.get('provider') == 'meta' else ('api_key', 'webhook_secret')
        for name in fields:
            if not values.get(name):
                self.add_error(name, '此接入方式需要填写该项。')
        return values


def _render(request, context, template, **values):
    from .workspace import render_page
    return render_page(request, context=context, route_name='accounts', title='渠道账号',
        template=template, values=values, styles=(), scripts=())


def create(request, *, context):
    api._actor(context, 'conversations.admin')
    form = AccountForm(request.POST if request.method == 'POST' else None,
        inboxes=views._managed_inboxes(context), initial={'idempotency_key': uuid.uuid4().hex})
    status = 200
    if request.method == 'POST':
        if form.is_valid():
            data = form.cleaned_data
            names = ('token', 'app_secret', 'verify_token') if data['provider'] == 'meta' else ('api_key', 'webhook_secret')
            try:
                channel_accounts.create_whatsapp(context, inbox_id=data['inbox'].pk, name=data['name'],
                    provider=data['provider'], provider_scope=data['provider_scope'], api_version=data['api_version'],
                    display_identity=data['display_identity'], values={name: data[name] for name in names},
                    idempotency_key=data['idempotency_key'])
                return redirect(reverse('conversations:accounts', kwargs={'site_id': context.site.pk}))
            except (ValidationError, api.CommandConflict) as error:
                form.add_error(None, error.messages[0] if isinstance(error, ValidationError) else str(error))
                status = 409 if isinstance(error, api.CommandConflict) else 400
        else:
            status = 400
    response = _render(request, context, 'service/channel_create.html', form=form)
    response.status_code = status
    return response


def accounts(request, *, context):
    inboxes = views._managed_inboxes(context)
    error, status = '', 200
    if request.method == 'POST':
        try:
            if request.POST.get('action') != 'switches':
                raise ValidationError('请选择有效的账号操作。')
            channel_accounts.set_switches(context, account_id=int(request.POST.get('account_id', '')),
                receive=request.POST.get('receive') == 'on', send=request.POST.get('send') == 'on',
                expected_revision=int(request.POST.get('revision', '')), idempotency_key=request.POST.get('key', ''))
            return redirect(reverse('conversations:accounts', kwargs={'site_id': context.site.pk}))
        except (ValueError, ValidationError, api.CommandConflict) as problem:
            error = problem.messages[0] if isinstance(problem, ValidationError) else str(problem) if isinstance(problem, api.CommandConflict) else '账号或版本无效，请刷新。'
            status = 409 if isinstance(problem, api.CommandConflict) else 400
    rows = list(ChannelAccount.objects.filter(inbox__in=inboxes).select_related('inbox', 'active_binding__connection').order_by('id'))
    for account in rows:
        account.operation_key = uuid.uuid4().hex
        account.webhook_url = (settings.CONVERSATIONS_PUBLIC_URL.rstrip('/') + reverse('whatsapp_webhook',
            kwargs={'account_key': account.account_key, 'binding_id': account.active_binding_id})) if account.active_binding_id else ''
    response = _render(request, context, 'service/channels.html', accounts=rows, error=error,
        can_create='conversations.admin' in context.permissions)
    response.status_code = status
    return response
