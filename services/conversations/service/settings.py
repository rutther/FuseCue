"""Independent service settings; no imports from the website project."""
import os
import hashlib
from pathlib import Path
from urllib.parse import urlsplit
from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parents[1]
SECRET_KEY = os.environ.get('CONVERSATIONS_SECRET_KEY', '')
if len(SECRET_KEY) < 24:
    raise ImproperlyConfigured('CONVERSATIONS_SECRET_KEY must be configured outside the database.')
DEBUG = False
ALLOWED_HOSTS = [v.strip() for v in os.environ.get('CONVERSATIONS_ALLOWED_HOSTS', 'localhost,127.0.0.1').split(',') if v.strip()]
INSTALLED_APPS = ['django.contrib.auth', 'django.contrib.contenttypes', 'django.contrib.sessions',
                  'django.contrib.staticfiles', 'identity', 'siteos_conversations.apps.ConversationsConfig',
                  'serviceauth', 'oauth2_provider']
MIDDLEWARE = ['django.middleware.security.SecurityMiddleware', 'django.contrib.sessions.middleware.SessionMiddleware',
              'django.middleware.common.CommonMiddleware', 'django.contrib.auth.middleware.AuthenticationMiddleware',
              'serviceauth.authentication.ServiceBearerMiddleware', 'django.middleware.csrf.CsrfViewMiddleware',
              'service.business_admission.BusinessMaintenanceMiddleware',
              'django.middleware.clickjacking.XFrameOptionsMiddleware']
CONVERSATIONS_COMMAND_GUARD='service.business_admission.command_guard'
CONVERSATIONS_DELIVERY_AUTHORIZER='service.outbound_authorization.authorize'
CONVERSATIONS_OUTBOUND_POLICIES={'whatsapp': 'siteos_whatsapp.policy.validate_text'}
CONVERSATIONS_MESSAGE_VALIDATOR='service.channel_templates.validate_message'
CONVERSATIONS_TEMPLATE_COMPOSER=True
CONVERSATIONS_ATTACHMENT_PAGES=True
CONVERSATIONS_SOURCE_TESTS=os.environ.get('CONVERSATIONS_TEST_SQLITE')=='1'
ROOT_URLCONF = 'service.urls'
WSGI_APPLICATION = 'service.wsgi.application'
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
CONVERSATIONS_WORKSPACE_MODEL = 'identity.Workspace'
CONVERSATIONS_HEALTH_TOKEN = os.environ.get('CONVERSATIONS_HEALTH_TOKEN', '')
CONVERSATIONS_INSTANCE_ID = os.environ.get('CONVERSATIONS_INSTANCE_ID', '')
CONVERSATIONS_RELEASE_DIGEST = os.environ.get('CONVERSATIONS_RELEASE_DIGEST', '')
CONVERSATIONS_ROUTE_NAMESPACE = 'conversations'
CONVERSATIONS_PAGE_RENDERER = 'service.workspace.render_page'
CONVERSATIONS_ASSET_ROOT = Path(os.environ.get('CONVERSATIONS_ASSET_ROOT', str(BASE_DIR / 'assets')))
# Separate migration lineage for the separate physical database; original plugin
# migrations stay immutable for the existing in-process installation.
MIGRATION_MODULES = {'siteos_conversations': 'service.domain_migrations'}
DATABASES = {'default': {'ENGINE': 'django.db.backends.postgresql',
    'NAME': os.environ.get('CONVERSATIONS_DB_NAME', 'conversations'),
    'USER': os.environ.get('CONVERSATIONS_DB_USER', 'conversations'),
    'PASSWORD': os.environ.get('CONVERSATIONS_DB_PASSWORD', ''),
    'HOST': os.environ.get('CONVERSATIONS_DB_HOST', '127.0.0.1'),
    'PORT': os.environ.get('CONVERSATIONS_DB_PORT', '5432')}}
DATABASES['default']['OPTIONS'] = {option: os.environ['CONVERSATIONS_DB_' + option.upper()]
    for option in ('sslmode', 'sslrootcert', 'sslcert', 'sslkey') if 'CONVERSATIONS_DB_' + option.upper() in os.environ}
if os.environ.get('CONVERSATIONS_TEST_SQLITE') == '1':
    import sys
    if not any(arg in ('test', 'makemigrations') or arg.endswith('test_conversation_service.py') for arg in sys.argv):
        raise ImproperlyConfigured('SQLite is reserved for explicit isolated source tests.')
    DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}}
TEMPLATES = [{'BACKEND': 'django.template.backends.django.DjangoTemplates', 'DIRS': [BASE_DIR / 'templates'],
              'APP_DIRS': True, 'OPTIONS': {'context_processors': ['django.template.context_processors.request',
                                                                 'django.contrib.auth.context_processors.auth']}}]
USE_TZ = True
TIME_ZONE = 'UTC'
LANGUAGE_CODE = 'zh-hans'
LOGIN_URL = '/login/'
LOGIN_REDIRECT_URL = '/app/'
LOGOUT_REDIRECT_URL = '/login/'
STATIC_URL = '/static/'
MEDIA_ROOT = os.environ.get('CONVERSATIONS_MEDIA_ROOT', str(BASE_DIR / 'private-media'))
FILE_UPLOAD_TEMP_DIR = os.environ.get('CONVERSATIONS_TEMP_ROOT') or None
try:
    CONVERSATIONS_MEDIA_WORKSPACE_QUOTA = int(os.environ.get('CONVERSATIONS_MEDIA_WORKSPACE_QUOTA', str(1024**3)))
    CONVERSATIONS_MEDIA_FILE_LIMIT = int(os.environ.get('CONVERSATIONS_MEDIA_FILE_LIMIT', str(25 * 1024**2)))
    CONVERSATIONS_MEDIA_HEADROOM_BYTES = int(os.environ.get('CONVERSATIONS_MEDIA_HEADROOM_BYTES', str(64 * 1024**2)))
except ValueError:
    raise ImproperlyConfigured('Media capacity settings must be byte counts.') from None
# Media is deliberately not served by Django's public static routes.
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
CONVERSATIONS_PUBLIC_URL=os.environ.get('CONVERSATIONS_PUBLIC_URL','')
_http=os.environ.get('CONVERSATIONS_LOCAL_HTTP','0')
_proxy=os.environ.get('CONVERSATIONS_TRUST_PROXY','0')
if _http not in ('0','1') or _proxy not in ('0','1'):
    raise ImproperlyConfigured('Use explicit local HTTP and trusted proxy flags.')
try:
    _origin=urlsplit(CONVERSATIONS_PUBLIC_URL)
    _valid_origin=bool(_origin.hostname and _origin.username is None and _origin.password is None
        and _origin.path in ('','/') and not _origin.query and not _origin.fragment
        and not any(c.isspace() or ord(c)<32 for c in CONVERSATIONS_PUBLIC_URL))
    if _origin.port is not None and not 1<=_origin.port<=65535:
        _valid_origin=False
except ValueError:
    _valid_origin=False
_public_host=(('['+_origin.hostname+']') if ':' in _origin.hostname else _origin.hostname) if _valid_origin else ''
if _http=='1':
    _local_hosts={'127.0.0.1','localhost','::1'}
    if (not _valid_origin or _origin.scheme!='http' or _origin.hostname not in _local_hosts
            or not ALLOWED_HOSTS or not set(ALLOWED_HOSTS)<={'127.0.0.1','localhost','[::1]'} or _proxy!='0'):
        raise ImproperlyConfigured('Local HTTP is only for an explicitly configured loopback tunnel.')
    SESSION_COOKIE_SECURE=False
    CSRF_COOKIE_SECURE=False
SECURE_PROXY_SSL_HEADER=None
if _proxy=='1':
    if not _valid_origin or _origin.scheme!='https' or _public_host not in ALLOWED_HOSTS:
        raise ImproperlyConfigured('Trusted TLS proxy requires an approved HTTPS origin and matching host.')
    SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO','https')
CSRF_TRUSTED_ORIGINS=[_origin.scheme+'://'+_origin.netloc] if _valid_origin and _origin.scheme=='https' else []
# A restored physical copy retains its business ID and signing keys. Browsers
# share cookies across ports, so the approved deployment origin must also scope
# both cookies. Use startup configuration, never an incoming Host/header value.
_cookie_identity=CONVERSATIONS_INSTANCE_ID or 'uninitialized-conversations'
if _valid_origin and _origin.scheme in ('http','https'):
    _cookie_origin='\0'.join((_origin.scheme,_origin.hostname.lower(),str(_origin.port or (443 if _origin.scheme=='https' else 80))))
    _cookie_identity+='\0'+_cookie_origin
_cookie_scope=hashlib.sha256(_cookie_identity.encode()).hexdigest()[:12]
SESSION_COOKIE_NAME='cv_'+_cookie_scope+'_session'
CSRF_COOKIE_NAME='cv_'+_cookie_scope+'_csrf'
CSRF_FAILURE_VIEW = 'service.http_api.csrf_failure'
SESSION_COOKIE_SAMESITE = 'Lax'
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'DENY'
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator', 'OPTIONS': {'min_length': 12}},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'}]

from serviceauth.config import provider_settings
OAUTH2_PROVIDER_APPLICATION_MODEL = 'serviceauth.Application'
OAUTH2_PROVIDER_ACCESS_TOKEN_MODEL = 'serviceauth.AccessToken'
OAUTH2_PROVIDER_REFRESH_TOKEN_MODEL = 'serviceauth.RefreshToken'
OAUTH2_PROVIDER_ID_TOKEN_MODEL = 'serviceauth.IDToken'
OAUTH2_PROVIDER_GRANT_MODEL = 'serviceauth.Grant'
_oidc_key = os.environ.get('CONVERSATIONS_OIDC_SIGNING_KEY', '')
_oidc_encoded_key = os.environ.get('CONVERSATIONS_OIDC_SIGNING_KEY_B64', '')
if _oidc_encoded_key:
    import base64
    import binascii
    if _oidc_key:
        raise ImproperlyConfigured('OIDC signing key must have one configured source.')
    try:
        _oidc_key = base64.b64decode(_oidc_encoded_key, validate=True).decode('ascii')
    except (ValueError, UnicodeError, binascii.Error):
        raise ImproperlyConfigured('OIDC signing key encoding is invalid.') from None
OAUTH2_PROVIDER = provider_settings(CONVERSATIONS_PUBLIC_URL, _oidc_key)
