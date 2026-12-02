"""Provider template refresh and single-conversation composition; no bulk sends."""
import uuid
from django import forms
from django.core.exceptions import ValidationError
from django.http import Http404
from django.shortcuts import redirect
from django.urls import reverse
from identity.models import ChannelTemplate
from siteos_conversations import api, views
from siteos_conversations.models import ChannelAccount
from siteos_whatsapp.types import WhatsAppCloudError
from . import channel_templates


class RefreshForm(forms.Form):
    waba_id = forms.RegexField(r'^[0-9]{1,40}$', label='WhatsApp Business Account ID', max_length=40)
    name = forms.RegexField(r'^[a-z0-9_]{1,512}$', label='平台上的模板名称', max_length=512)
    language = forms.RegexField(r'^[a-zA-Z_]{2,20}$', label='语言代码', max_length=20, help_text='例如 en_US、zh_CN，以平台模板为准。')


def render(request, context, template, title, values, status=200):
    from .workspace import render_page
    response = render_page(request, context=context, route_name='accounts' if template == 'templates' else 'inbox',
        title=title, template='service/'+template+'.html', values=values, styles=(), scripts=())
    response.status_code = status
    return response


def templates(request, *, context, account_id):
    account = ChannelAccount.objects.filter(pk=account_id, inbox__in=views._managed_inboxes(context)).first()
    if account is None:
        raise Http404
    form = RefreshForm(request.POST or None)
    notice, status = '', 200
    if request.method == 'POST':
        if form.is_valid():
            try:
                row = channel_templates.refresh(context, account.pk, **form.cleaned_data)
                notice = '已读取平台模板，当前状态：' + row.status
            except (ValueError, ValidationError, WhatsAppCloudError) as error:
                form.add_error(None, error.messages[0] if isinstance(error, ValidationError) else str(error))
                status = 400
        else:
            status = 400
    rows = list(ChannelTemplate.objects.filter(binding_id=account.active_binding_id).order_by('name', 'language'))
    for row in rows:
        row.unsupported_reason = channel_templates.composer(row)['unsupported_reason']
    return render(request, context, 'templates', '消息模板', {'account': account, 'form': form, 'templates': rows,
        'notice': notice}, status=status)


class ComposeForm(forms.Form):
    template_id = forms.IntegerField(widget=forms.HiddenInput)
    expected_revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    idempotency_key = forms.CharField(max_length=100, widget=forms.HiddenInput)

    def __init__(self, *args, schema, **kwargs):
        super().__init__(*args, **kwargs)
        for field in schema['fields']:
            self.fields[field['name']] = forms.CharField(label=field['label'], max_length=field['max_length'])


def compose(request, *, context, conversation_id):
    api._actor(context, 'conversations.reply')
    thread = api.visible_conversations(context).select_related('account').filter(pk=conversation_id, privacy_state='active').first()
    if thread is None:
        raise Http404
    rows = ChannelTemplate.objects.filter(binding_id=thread.account.active_binding_id).order_by('name', 'language')
    selected_id = request.POST.get('template_id') if request.method == 'POST' else request.GET.get('template')
    selected = rows.filter(pk=int(selected_id)).first() if str(selected_id or '').isdigit() else None
    form, schema, error, status = None, None, '', 200
    if selected:
        schema = channel_templates.composer(selected)
        form = ComposeForm(request.POST if request.method == 'POST' else None, schema=schema,
            initial={'template_id': selected.pk, 'expected_revision': thread.revision, 'idempotency_key': uuid.uuid4().hex})
        if request.method == 'POST' and form.is_valid():
            data = form.cleaned_data
            try:
                channel_templates.queue(context, thread.pk, template_id=selected.pk,
                    values={field['name']: data[field['name']] for field in schema['fields']},
                    expected_revision=data['expected_revision'], idempotency_key=data['idempotency_key'])
                return redirect(reverse('conversations:inbox', kwargs={'site_id': context.site.pk}) + '?thread=' + str(thread.pk))
            except (ValidationError, api.CommandConflict) as problem:
                error = problem.messages[0] if isinstance(problem, ValidationError) else str(problem)
                status = 409 if isinstance(problem, api.CommandConflict) else 400
                # Definitive local rejection only; nothing has been queued here.
                data = request.POST.copy()
                data.update(expected_revision=str(thread.revision), idempotency_key=uuid.uuid4().hex)
                form = ComposeForm(data, schema=schema)
        elif request.method == 'POST':
            status = 400
    elif request.method == 'POST':
        error, status = '请选择属于当前号码的模板。', 400
    return render(request, context, 'template_compose', '发送模板', {'thread': thread, 'templates': rows,
        'selected_template': selected, 'schema': schema, 'form': form, 'error': error}, status=status)
