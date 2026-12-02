"""Small provider-owned template catalog and a durable template submission path."""
from datetime import timedelta
import re
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from identity.models import ChannelTemplate
from siteos_conversations import api, configuration, outbound
from siteos_conversations.models import ChannelAccount, Message, DeliveryAttempt
from siteos_whatsapp.template_composer import template_composer_schema, compose_template_parameters, render_template_text
from siteos_conversations.admission import admitted


def fetch(binding, *, waba_id, name, language):
    from .channel_runtime import client_for
    from siteos_whatsapp.template_catalog import fetch as read_provider
    return read_provider(client_for(binding), provider=binding.connection.provider,
        waba_id=waba_id, name=name, language=language)


def definition_digest(data):
    return api._digest({key: data.get(key, '') for key in ('name', 'language', 'category', 'components')})


def refresh(context, account_id, *, waba_id, name, language):
    # Authorize before external IO; recheck authority and binding before saving.
    actor = api._actor(context, 'conversations.manage')
    account = ChannelAccount.objects.select_related('active_binding__connection').get(pk=account_id, inbox__site=context.site)
    configuration._inbox(context, actor, account.inbox_id)
    if account.active_binding is None or account.channel != 'whatsapp':
        raise ValidationError('请先完成 WhatsApp 号码配置。')
    data = fetch(account.active_binding, waba_id=waba_id, name=name, language=language)
    @admitted('write')
    @transaction.atomic
    def persist():
        actor = api._actor(context, 'conversations.manage')
        current = ChannelAccount.objects.select_for_update().get(pk=account.pk)
        configuration._inbox(context, actor, current.inbox_id)
        if current.active_binding_id != account.active_binding_id:
            raise ValidationError('号码配置已改变，请刷新模板。')
        row, _ = ChannelTemplate.objects.update_or_create(binding_id=current.active_binding_id, name=name, language=language,
            defaults={'waba_id': waba_id, 'status': data['status'].upper(), 'category': data['category'].upper(),
                'components_json': data['components'], 'definition_digest': definition_digest(data), 'synced_at': timezone.now()})
        return row
    return persist()


def composer(template):
    schema = template_composer_schema(template)
    if schema['media_header'] or schema['authentication']:
        schema['unsupported_reason'] = 'V1 支持普通文本模板及按钮；媒体标题和验证码模板暂不可发送。'
    return schema


def parameters(thread, template, values):
    if template.status != 'APPROVED':
        raise ValidationError('模板尚未批准或已暂停，不能发送。')
    if template.synced_at < timezone.now() - timedelta(hours=24):
        raise ValidationError('模板状态需要刷新，请在渠道账号中重新读取。')
    schema = composer(template)
    if schema['unsupported_reason']:
        raise ValidationError(schema['unsupported_reason'])
    if not isinstance(values, dict) or set(values) != {field['name'] for field in schema['fields']}:
        raise ValidationError('请完整填写当前模板的变量。')
    if not re.fullmatch(r'\+?[1-9][0-9]{5,14}', thread.external_contact_id):
        raise ValidationError('收件号码无效。')
    try:
        components = compose_template_parameters(template, values)
        text = render_template_text(template, values)
    except ValueError as error:
        raise ValidationError(str(error)) from None
    payload = {'messaging_product': 'whatsapp', 'to': thread.external_contact_id.lstrip('+'), 'type': 'template',
        'template': {'name': template.name, 'language': {'code': template.language}, 'components': components}}
    return text, payload


def _template(binding, template_id):
    row = ChannelTemplate.objects.filter(pk=template_id, binding=binding).first()
    if row is None:
        raise ValidationError('模板不属于当前号码配置。')
    return row


def queue(context, conversation_id, *, template_id, values, expected_revision, idempotency_key):
    def change(actor, thread):
        binding = outbound.active_binding(thread)
        template = _template(binding, template_id)
        text, payload = parameters(thread, template, values)
        message = Message.objects.create(conversation=thread, binding=binding, author=actor, direction='outbound',
            state='queued', kind='template', body=text, parameters=payload, occurred_at=timezone.now(), identity_snapshot={
                'account_key': str(thread.account.account_key), 'binding_id': binding.pk,
                'template_id': template.pk, 'template_digest': template.definition_digest, 'template_values': values})
        DeliveryAttempt.objects.create(message=message, binding=binding)
        thread.last_message_at, thread.last_message_preview = message.occurred_at, text[:200]
        return message
    return api._command(context, conversation_id, 'message.queued', 'conversations.reply', expected_revision,
        idempotency_key, {'template': template_id, 'values': values}, change)


def validate_message(thread, message):
    if message.parameters.get('type') != 'template':
        raise ValidationError('当前发行版本不支持此消息类型。')
    binding = outbound.active_binding(thread)
    snapshot = message.identity_snapshot
    template = _template(binding, snapshot.get('template_id'))
    if snapshot.get('template_digest') != template.definition_digest:
        raise ValidationError('模板内容已改变，请重新确认。')
    text, payload = parameters(thread, template, snapshot.get('template_values'))
    if text != message.body or payload != message.parameters:
        raise ValidationError('已排队模板内容不一致。')
    return binding, payload


def check_before_send(binding, payload, message_key):
    message = Message.objects.filter(message_key=message_key, binding=binding, parameters=payload).first()
    if message is None:
        raise ValidationError('模板发送记录不匹配。')
    template = _template(binding, message.identity_snapshot.get('template_id'))
    data = fetch(binding, waba_id=template.waba_id, name=template.name, language=template.language)
    if data.get('status', '').upper() != 'APPROVED' or definition_digest(data) != template.definition_digest:
        raise ValidationError('平台模板已停用或改变，请刷新后重新确认。')
