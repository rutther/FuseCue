"""V1 channel setup composes existing domain commands in one transaction."""
import hashlib
import re
from django.core.exceptions import PermissionDenied, ValidationError
from siteos_conversations import configuration
from siteos_conversations.api import _text
from siteos_conversations.models import ChannelAccount, AccountBinding
from siteos_whatsapp.ycloud import e164_phone
from . import channel_credentials
from .channel_runtime import client_for


def create_whatsapp(context, *, inbox_id, name, provider, provider_scope, api_version,
                    display_identity, values, idempotency_key):
    _text(name, 120)
    _text(idempotency_key, 100)
    _text(display_identity, 120, empty=True)
    if provider == 'meta':
        if not isinstance(provider_scope, str) or not re.fullmatch('[0-9]{1,40}', provider_scope):
            raise ValidationError('请填写 Meta Phone Number ID。')
        if not isinstance(api_version, str) or not re.fullmatch(r'v[0-9]{1,3}\.[0-9]{1,2}', api_version):
            raise ValidationError('请填写明确的 Meta API 版本，例如 v24.0。')
        config = {'api_version': api_version}
    elif provider == 'ycloud':
        try:
            provider_scope = e164_phone(provider_scope)
        except ValueError as exc:
            raise ValidationError(str(exc)) from None
        config = {}
    else:
        raise ValidationError('当前支持 Meta Cloud API 和 YCloud。')
    subkey = 'wa:' + hashlib.sha256(idempotency_key.encode()).hexdigest()
    def change(actor, inbox):
        if AccountBinding.objects.filter(account__inbox__site=context.site,
                connection__provider=provider, provider_scope=provider_scope, retired_at__isnull=True).exists():
            raise ValidationError('此工作区已配置这个号码，请管理原账号，不要重复创建。')
        reference = channel_credentials.store(context, provider=provider, values=values,
                                             idempotency_key=subkey + ':secret')
        link = configuration.create_connection(context, label=name, provider=provider,
            credential_ref=reference, idempotency_key=subkey + ':connection')
        link.enabled = True
        link.save(update_fields=['enabled'])
        account = configuration.create_account(context, inbox_id=inbox.pk, name=name,
            channel='whatsapp', idempotency_key=subkey + ':account')
        account = configuration.bind_account(context, account_id=account.pk, connection_id=link.pk,
            provider_scope=provider_scope, configuration=config, display_identity=display_identity,
            expected_revision=account.revision, idempotency_key=subkey + ':binding')
        # Construction checks local configuration only; never claim platform verification.
        client_for(account.active_binding)
        return account, {'inbox_id': inbox.pk, 'account_id': account.pk}
    payload = {'inbox': inbox_id, 'name': name, 'provider': provider, 'scope': provider_scope,
        'config': config, 'identity': display_identity, 'values': values}
    # _execute stores only the payload fingerprint, never credential contents.
    return configuration._execute(context, 'whatsapp.account_configured', idempotency_key, payload,
        ChannelAccount, lambda actor: configuration._inbox(context, actor, inbox_id), change,
        permission='conversations.admin')


def set_switches(context, *, account_id, receive, send, expected_revision, idempotency_key):
    if type(receive) is not bool or type(send) is not bool:
        raise ValidationError('请选择明确的接收和发送状态。')
    def authorize(actor):
        account = ChannelAccount.objects.select_for_update().filter(pk=account_id,
            inbox__site=context.site, channel='whatsapp').first()
        if account is None:
            raise PermissionDenied('没有此渠道账号的管理权限。')
        configuration._inbox(context, actor, account.inbox_id)
        return account
    def change(actor, account):
        configuration._revision(account.revision, expected_revision)
        if receive or send:
            binding = account.active_binding
            if (binding is None or binding.retired_at or not binding.connection.enabled
                    or binding.connection.site_id != context.site.pk):
                raise ValidationError('请先配置当前账号的有效连接。')
            client_for(binding)
        account.receive_enabled, account.send_enabled = receive, send
        account.state = 'ready' if receive or send else 'paused'
        account.revision += 1
        account.save(update_fields=['receive_enabled', 'send_enabled', 'state', 'revision'])
        return account, {'inbox_id': account.inbox_id, 'account_id': account.pk,
                         'receive_enabled': receive, 'send_enabled': send}
    return configuration._execute(context, 'account.switches_changed', idempotency_key,
        {'account': account_id, 'receive': receive, 'send': send, 'revision': expected_revision},
        ChannelAccount, authorize, change)
