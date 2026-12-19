from __future__ import annotations

import json
from contextlib import nullcontext

from django import forms
from django.db import DatabaseError, connection, transaction

from leads.email_delivery import (
    SMTP_CONFIG_SECRET_KEY,
    SMTP_PASSWORD_SECRET_KEY,
    load_runtime_email_config,
    load_stored_smtp_settings,
    smtp_password_exists,
)

from .secret_store import SecretVaultConfigurationError, delete_secret, store_secret


SECURITY_CHOICES = (
    ('ssl', 'SSL / TLS（通常为 465）'),
    ('tls', 'STARTTLS（通常为 587）'),
    ('none', '不加密（不建议）'),
)


class SmtpSettingsForm(forms.Form):
    enabled = forms.BooleanField(label='启用邮件通知', required=False)
    host = forms.CharField(
        label='SMTP 服务器',
        max_length=255,
        widget=forms.TextInput(attrs={'placeholder': '例如：smtphz.qiye.163.com'}),
    )
    port = forms.IntegerField(label='端口', min_value=1, max_value=65535)
    security = forms.ChoiceField(label='连接加密', choices=SECURITY_CHOICES)
    username = forms.EmailField(
        label='发信邮箱账号',
        widget=forms.EmailInput(attrs={'placeholder': '完整企业邮箱地址'}),
    )
    from_email = forms.EmailField(
        label='邮件发件人',
        widget=forms.EmailInput(attrs={'placeholder': '通常与发信邮箱账号相同'}),
    )
    password = forms.CharField(
        label='客户端授权密码',
        required=False,
        strip=False,
        widget=forms.PasswordInput(render_value=False, attrs={'autocomplete': 'new-password', 'placeholder': '留空表示保持已保存密码'}),
        help_text='使用邮箱服务商生成的客户端授权密码；系统加密保存且不会再次回显。',
    )
    clear_stored_config = forms.BooleanField(label='删除后台 SMTP 配置', required=False)
    test_recipient = forms.EmailField(
        label='测试收件人',
        required=False,
        widget=forms.EmailInput(attrs={'placeholder': '保存并测试时接收测试邮件'}),
    )

    def __init__(self, *args, updated_by: str = 'django-console', default_email: str = '', **kwargs):
        super().__init__(*args, **kwargs)
        self.updated_by = updated_by
        self.password_exists = smtp_password_exists()
        self.vault_configuration_error = ''
        try:
            with transaction.atomic() if connection.in_atomic_block else nullcontext():
                self.stored_settings = load_stored_smtp_settings()
        except SecretVaultConfigurationError as exc:
            self.stored_settings = {}
            self.vault_configuration_error = str(exc) + ' 请联系管理员恢复原独立密钥配置，不要以新密钥覆盖已有凭据。'
        except (DatabaseError, ValueError):
            self.stored_settings = {}
            self.vault_configuration_error = '无法读取已保存的 SMTP 配置。请恢复原密钥或有效配置；原加密凭据已保留，未自动覆盖。'
        runtime = load_runtime_email_config()
        runtime_source = getattr(runtime, 'source', '')
        if runtime_source == 'error' and not self.vault_configuration_error:
            self.vault_configuration_error = '无法读取已保存的 SMTP 配置或授权密码。请恢复原密钥或有效配置；原加密凭据已保留，未自动覆盖。'
        if not self.is_bound:
            security = 'ssl' if runtime.use_ssl else ('tls' if runtime.use_tls else 'none')
            username = runtime.username or default_email
            runtime_ready = bool(getattr(runtime, 'ready', False))
            saved_sender = runtime.from_email if runtime_source == 'vault' or runtime_ready else ''
            self.initial.update(
                {
                    'enabled': bool(self.stored_settings.get('enabled', runtime_ready)),
                    'host': runtime.host if runtime.host not in {'', 'localhost', '127.0.0.1'} else 'smtphz.qiye.163.com',
                    'port': runtime.port if runtime.port not in {0, 25} else 465,
                    'security': security if runtime.host not in {'', 'localhost', '127.0.0.1'} else 'ssl',
                    'username': username,
                    'from_email': saved_sender if '@' in saved_sender else username,
                    'test_recipient': default_email or username,
                }
            )

    def clean(self):
        cleaned = super().clean()
        if self.data.get('action') == 'clear' and not cleaned.get('clear_stored_config'):
            self.add_error('clear_stored_config', '请先确认删除后台保存的服务器、账号和授权密码。')
        if cleaned.get('clear_stored_config'):
            # A confirmed deletion validates only its confirmation, not unused
            # replacement fields. Save validation and middleware CSRF/role gates
            # are unchanged. Do not retain a supplied password in delete audit metadata.
            self.errors.clear()
            return {'clear_stored_config': True}
        if self.vault_configuration_error:
            self.add_error(None, self.vault_configuration_error)
        testing = self.data.get('action') == 'save_test'
        if (cleaned.get('enabled') or testing) and not (self.password_exists or cleaned.get('password')):
            self.add_error('password', '启用通知或发送测试邮件需要客户端授权密码。')
        if testing and not cleaned.get('test_recipient'):
            self.add_error('test_recipient', '发送测试邮件前请填写测试收件人。')
        return cleaned

    def save(self) -> None:
        if self.cleaned_data.get('clear_stored_config'):
            delete_secret(SMTP_CONFIG_SECRET_KEY)
            delete_secret(SMTP_PASSWORD_SECRET_KEY)
            self.password_exists = False
            return

        payload = {
            'enabled': bool(self.cleaned_data.get('enabled')),
            'host': self.cleaned_data['host'].strip(),
            'port': int(self.cleaned_data['port']),
            'security': self.cleaned_data['security'],
            'username': self.cleaned_data['username'].strip(),
            'from_email': self.cleaned_data['from_email'].strip(),
            'timeout': 8,
        }
        store_secret(
            secret_key=SMTP_CONFIG_SECRET_KEY,
            plaintext=json.dumps(payload, ensure_ascii=True, separators=(',', ':')),
            updated_by=self.updated_by,
        )
        password = self.cleaned_data.get('password') or ''
        if password:
            store_secret(
                secret_key=SMTP_PASSWORD_SECRET_KEY,
                plaintext=password,
                updated_by=self.updated_by,
            )
            self.password_exists = True
