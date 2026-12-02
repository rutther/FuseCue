"""Standard-provider posture, independent of the website or a request Host."""
SCOPES = {
    'openid': '稳定人员身份', 'workspaces.read': '读取获准工作区',
    'conversations.read': '读取会话', 'conversations.reply': '会话回复及内部备注',
    'conversations.assign': '分配会话', 'conversations.manage': '管理收件范围',
    'conversations.admin': '工作区管理', 'events.read': '读取授权事件摘要',
    'panels.read': '读取授权面板',
}
MACHINE_SCOPES = frozenset({'workspaces.read', 'events.read', 'panels.read'})


def provider_settings(origin, signing_key=''):
    if signing_key:
        from django.core.exceptions import ImproperlyConfigured
        from cryptography.exceptions import UnsupportedAlgorithm
        from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
        from cryptography.hazmat.primitives.serialization import load_pem_private_key
        try:
            key = load_pem_private_key(signing_key.encode(), password=None)
            if not isinstance(key, RSAPrivateKey) or key.key_size < 3072:
                raise ValueError('Unapproved key type or strength')
        except (ValueError, TypeError, AttributeError, UnsupportedAlgorithm):
            raise ImproperlyConfigured('OIDC需要独立的RSA私钥（至少3072位）。') from None
    origin = origin.rstrip('/')
    values = {
        'OAUTH2_VALIDATOR_CLASS': 'serviceauth.validator.ServiceOAuthValidator',
        'OAUTH2_BACKEND_CLASS': 'serviceauth.backend.ServiceOAuthCore',
        'SCOPES': SCOPES, 'DEFAULT_SCOPES': [], 'PKCE_REQUIRED': True,
        'ACCESS_TOKEN_EXPIRE_SECONDS': 300, 'AUTHORIZATION_CODE_EXPIRE_SECONDS': 60,
        'REFRESH_TOKEN_EXPIRE_SECONDS': 86400, 'ID_TOKEN_EXPIRE_SECONDS': 300,
        'ROTATE_REFRESH_TOKEN': True, 'REFRESH_TOKEN_REUSE_PROTECTION': True,
        'REFRESH_TOKEN_GRACE_PERIOD_SECONDS': 0,
        'ALLOWED_REDIRECT_URI_SCHEMES': ['https'], 'ALLOW_URI_WILDCARDS': False,
        'ALLOW_LOCALHOST_LOOPBACK': False, 'DCR_ENABLED': False, 'CIMD_ENABLED': False,
        'OAUTH2_GRANT_TYPES_SUPPORTED': ['authorization_code', 'refresh_token', 'client_credentials'],
        'OAUTH2_RESPONSE_TYPES_SUPPORTED': ['code'], 'OIDC_RESPONSE_TYPES_SUPPORTED': ['code'],
        'OIDC_ENABLED': bool(signing_key and origin), 'OIDC_RSA_PRIVATE_KEY': signing_key,
        'OIDC_ISS_ENDPOINT': origin + '/oauth' if origin else '',
        'OAUTH2_PROTECTED_RESOURCE_IDENTIFIER': origin + '/api/v1/' if origin else '',
        'RESOURCE_SERVER_TOKEN_RESOURCE_VALIDATOR': 'serviceauth.validator.resource_matches',
    }
    for name in ('IMPLICIT_GRANT', 'PASSWORD_GRANT', 'PKCE_METHOD', 'ACCESS_TOKEN_TRANSPORT',
                 'AUTHZ_RESPONSE_ISS', 'TOKEN_STORAGE', 'REFRESH_TOKEN', 'REDIRECT_URI_SCHEME',
                 'REDIRECT_URI_MATCHING', 'PKCE_REQUIRED'):
        values['COMPLIANT_BCP_RFC9700_' + name] = True
    return values


def resource_uri():
    from django.conf import settings
    from tools.service_deployer.network_policy import validate_origin
    value = validate_origin(settings.CONVERSATIONS_PUBLIC_URL)
    return value.rstrip('/') + '/api/v1/'
