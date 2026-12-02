"""Public v1 configuration commands. Referenced credentials never enter events.

Creating an account or binding only creates a draft. A channel adapter must
validate its concrete configuration before any receiving or sending is enabled.
"""
import json
import re
from types import MappingProxyType

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from .api import CommandConflict, _actor, _digest, _text
from .models import (AccountBinding, ChannelAccount, ConfigurationReceipt, Connection,
                     DeliveryAttempt, Event, Inbox, InboxMember)
from .admission import admitted


def commands():
    return MappingProxyType({'create_inbox': create_inbox, 'set_member': set_member,
                              'create_account': create_account, 'create_connection': create_connection,
                              'bind_account': bind_account})


@admitted('write')
def _execute(context, name, key, payload, result_model, authorize, change, *, permission='conversations.manage'):
    _text(key, 100)
    fingerprint = _digest({'command': name, 'payload': payload})
    with transaction.atomic():
        actor = _actor(context, permission)
        if callable(getattr(context, 'authorize_configuration_write', None)):
            context.authorize_configuration_write()
        workspace_model = Inbox._meta.get_field('site').remote_field.model
        site = workspace_model.objects.select_for_update(no_key=True).filter(pk=context.site.pk, enabled=True).first()
        if site is None:
            raise PermissionDenied('站点不可用。')
        subject = authorize(actor)
        receipt = ConfigurationReceipt.objects.filter(site=site, actor=actor, key=key).first()
        if receipt:
            if receipt.command != name or receipt.payload_sha256 != fingerprint:
                raise CommandConflict('同一操作标识对应了不同配置。')
            return result_model.objects.get(pk=receipt.result['id'])
        result, scope = change(actor, subject)
        ConfigurationReceipt.objects.create(site=site, actor=actor, key=key, command=name,
                            payload_sha256=fingerprint, result={'id': result.pk})
        Event.objects.create(site=site, event_type=name,
                            payload={'actor_id': actor.pk, 'record_id': result.pk, **scope})
        return result


def _inbox(context, actor, inbox_id):
    allowed = context.allowed_inbox_ids() if callable(getattr(context, 'allowed_inbox_ids', None)) else None
    if allowed is not None and inbox_id not in allowed:
        raise PermissionDenied('收件范围不在当前连接授权内。')
    inbox = Inbox.objects.select_for_update().filter(pk=inbox_id, site_id=context.site.pk, enabled=True).first()
    if inbox is None:
        raise PermissionDenied('没有此收件范围的管理权限。')
    if not actor.is_superuser and 'conversations.admin' not in context.permissions:
        if not InboxMember.objects.filter(inbox=inbox, user=actor, enabled=True, role='manager').exists():
            raise PermissionDenied('需要收件范围管理员权限。')
    return inbox


def _revision(current, expected):
    if type(expected) is not int or expected < 0:
        raise ValidationError('缺少有效的配置版本。')
    if current != expected:
        raise CommandConflict('配置已更新，请刷新后重试。')


def create_inbox(context, *, name, idempotency_key):
    _text(name, 120)
    name = name.strip()
    def change(actor, subject):
        if Inbox.objects.filter(site_id=context.site.pk, name=name).exists():
            raise ValidationError('当前站点已有同名收件范围。')
        inbox = Inbox.objects.create(site_id=context.site.pk, name=name)
        InboxMember.objects.create(inbox=inbox, user=actor, role='manager')
        return inbox, {'inbox_id': inbox.pk}
    return _execute(context, 'inbox.created', idempotency_key, {'name': name}, Inbox,
                    lambda actor: None, change, permission='conversations.admin')


def set_member(context, *, inbox_id, user_id, role, enabled, expected_revision, idempotency_key):
    if role not in ('viewer', 'agent', 'manager') or type(enabled) is not bool:
        raise ValidationError('成员角色或启用状态无效。')
    def change(actor, inbox):
        _revision(inbox.revision, expected_revision)
        if (not actor.is_superuser and 'conversations.admin' not in context.permissions
                and not InboxMember.objects.filter(inbox=inbox, user_id=user_id).exists()):
            raise PermissionDenied('新增收件成员需要会话管理员权限。')
        user = get_user_model().objects.filter(pk=user_id, is_active=True, is_staff=True).first()
        if user is None:
            raise ValidationError('请选择有效的后台账号。')
        member, _ = InboxMember.objects.update_or_create(inbox=inbox, user=user, defaults={'role': role, 'enabled': enabled})
        inbox.revision += 1
        inbox.save(update_fields=['revision'])
        return member, {'inbox_id': inbox.pk, 'member_id': member.pk}
    def authorize(actor):
        inbox = _inbox(context, actor, inbox_id)
        if callable(getattr(context, 'validate_member', None)):
            context.validate_member(user_id, enabled)
        return inbox
    return _execute(context, 'inbox.member_changed', idempotency_key,
                    {'inbox_id': inbox_id, 'user_id': user_id, 'role': role, 'enabled': enabled, 'revision': expected_revision},
                    InboxMember, authorize, change)


def create_account(context, *, inbox_id, name, channel, idempotency_key):
    _text(name, 120)
    if not isinstance(channel, str) or not re.fullmatch(r'[a-z][a-z0-9_.-]{0,79}', channel):
        raise ValidationError('渠道标识无效。')
    def change(actor, inbox):
        account = ChannelAccount.objects.create(inbox=inbox, name=name.strip(), channel=channel)
        return account, {'inbox_id': inbox.pk, 'account_id': account.pk}
    return _execute(context, 'account.created', idempotency_key,
                    {'inbox_id': inbox_id, 'name': name, 'channel': channel}, ChannelAccount,
                    lambda actor: _inbox(context, actor, inbox_id), change)


def create_connection(context, *, label, provider, credential_ref, idempotency_key):
    _text(label, 120)
    if not isinstance(provider, str) or not re.fullmatch(r'[a-z][a-z0-9_.-]{0,79}', provider):
        raise ValidationError('服务商标识无效。')
    if not isinstance(credential_ref, str) or not re.fullmatch(r'(?:env|secret):[A-Za-z0-9_./-]{1,200}', credential_ref):
        raise ValidationError('请使用受管密钥引用，不要填写原始密钥。')
    def change(actor, subject):
        link = Connection.objects.create(site_id=context.site.pk, label=label.strip(), provider=provider, credential_ref=credential_ref)
        return link, {'connection_id': link.pk}
    return _execute(context, 'connection.created', idempotency_key,
                    {'label': label, 'provider': provider, 'credential_ref': credential_ref}, Connection,
                    lambda actor: None, change, permission='conversations.admin')


def _configuration(value):
    if not isinstance(value, dict):
        raise ValidationError('绑定配置必须是对象。')
    def check(node, depth=0):
        if depth > 16:
            raise ValidationError('绑定配置层级过多。')
        if isinstance(node, dict):
            for key, child in node.items():
                if not isinstance(key, str) or re.sub(r'[_\-.]', '', key).lower() in (
                        'token', 'accesstoken', 'apikey', 'password', 'secret', 'appsecret', 'privatekey', 'authorization'):
                    raise ValidationError('绑定配置不能保存原始密钥，请使用受管密钥引用。')
                check(child, depth + 1)
        elif isinstance(node, list):
            for child in node:
                check(child, depth + 1)
    check(value)
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        raise ValidationError('绑定配置不是有效JSON。')
    if len(encoded.encode()) > 16384:
        raise ValidationError('绑定配置过大。')


def bind_account(context, *, account_id, connection_id, provider_scope, configuration, display_identity,
                 expected_revision, idempotency_key):
    _text(provider_scope, 255)
    _text(display_identity, 120, empty=True)
    _configuration(configuration)
    def authorize(actor):
        account = ChannelAccount.objects.select_for_update().filter(pk=account_id, inbox__site_id=context.site.pk).first()
        if account is None:
            raise PermissionDenied('无法管理此业务账号。')
        _inbox(context, actor, account.inbox_id)
        return account
    def change(actor, account):
        _revision(account.revision, expected_revision)
        link = Connection.objects.filter(pk=connection_id, site_id=context.site.pk).first()
        if link is None:
            raise PermissionDenied('授权连接不属于当前站点。')
        if account.active_binding_id and account.conversations.exists():
            original = account.active_binding
            if original.provider_scope != provider_scope or original.connection.provider != link.provider:
                raise ValidationError('已有会话的账号不能更换号码身份；请为新号码创建独立账号。')
        if DeliveryAttempt.objects.filter(binding__account=account, status__in=('queued', 'claimed', 'unknown')).exists():
            raise ValidationError('旧绑定仍有未完成或结果未知的投递，请先核对这些投递。')
        if AccountBinding.objects.filter(connection=link, provider_scope=provider_scope, retired_at__isnull=True).exclude(account=account).exists():
            raise ValidationError('该服务商身份已被另一个业务账号使用。')
        if account.active_binding_id:
            AccountBinding.objects.filter(pk=account.active_binding_id, account=account, retired_at__isnull=True).update(retired_at=timezone.now())
        sequence = (AccountBinding.objects.filter(account=account).aggregate(value=Max('sequence'))['value'] or 0) + 1
        binding = AccountBinding.objects.create(account=account, connection=link, sequence=sequence,
                    provider_scope=provider_scope, configuration=configuration, credential_ref=link.credential_ref)
        account.active_binding = binding
        account.display_identity = display_identity
        account.receive_enabled = account.send_enabled = False
        account.state = 'draft'
        account.revision += 1
        account.save(update_fields=['active_binding', 'display_identity', 'receive_enabled', 'send_enabled', 'state', 'revision'])
        return account, {'inbox_id': account.inbox_id, 'account_id': account.pk, 'binding_id': binding.pk}
    return _execute(context, 'account.binding_changed', idempotency_key,
                    {'account_id': account_id, 'connection_id': connection_id, 'scope': provider_scope, 'configuration': configuration,
                     'display_identity': display_identity, 'revision': expected_revision}, ChannelAccount, authorize, change)
