import os
import json
import socket
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv
from django.core.exceptions import ImproperlyConfigured
from .runtime_config import secret_value
from console.client_ip import parse_proxy_networks

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / '.env')


def env_list(name: str, default: str = '') -> list[str]:
    return [item.strip() for item in os.getenv(name, default).split(',') if item.strip()]


def env_bool(name: str, default: str = '0') -> bool:
    return os.getenv(name, default).strip().lower() in {'1', 'true', 'yes', 'on'}


DEBUG = env_bool('SITEOS_ADMIN_DEBUG', '0')
SITEOS_TRUSTED_PROXY_NETWORKS = parse_proxy_networks(env_list('SITEOS_TRUSTED_PROXY_CIDRS'))
SITEOS_META_RUNTIME_ENABLED = env_bool('SITEOS_META_RUNTIME_ENABLED', '0')
SITEOS_META_RUNTIME_ENVIRONMENT = os.getenv('SITEOS_META_RUNTIME_ENVIRONMENT', 'production')
SITEOS_META_RUNTIME_LOADER_VERSION = int(os.getenv('SITEOS_META_RUNTIME_LOADER_VERSION', '0'))
try:
    SITEOS_META_RUNTIME_SITE_ORIGINS = json.loads(os.getenv('SITEOS_META_RUNTIME_SITE_ORIGINS', '{}'))
    if not isinstance(SITEOS_META_RUNTIME_SITE_ORIGINS, dict) or any(
        not isinstance(code, str) or not isinstance(origins, list) or
        any(not isinstance(origin, str) for origin in origins)
        for code, origins in SITEOS_META_RUNTIME_SITE_ORIGINS.items()
    ):
        raise ValueError('Expected site-code to origin-list mapping')
except (ValueError, TypeError) as exc:
    raise ImproperlyConfigured('SITEOS_META_RUNTIME_SITE_ORIGINS must be a JSON object of site origin lists.') from exc
SECRET_KEY = secret_value('SITEOS_ADMIN_SECRET_KEY').strip()
if not SECRET_KEY:
    if DEBUG:
        SECRET_KEY = 'siteos-v2-admin-dev-only-secret'
    else:
        raise ImproperlyConfigured('SITEOS_ADMIN_SECRET_KEY is required when DEBUG is disabled.')
ALLOWED_HOSTS = env_list('SITEOS_ADMIN_ALLOWED_HOSTS', '127.0.0.1,localhost,testserver')
if DEBUG and '*' not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append('*')
if '*' not in ALLOWED_HOSTS:
    try:
        for candidate in socket.gethostbyname_ex(socket.gethostname())[2]:
            if candidate and candidate not in ALLOWED_HOSTS:
                ALLOWED_HOSTS.append(candidate)
    except OSError:
        pass

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'console',
    'leads',
    'marketing',
    'sitecore',
    'pluginhost.apps.PluginHostConfig',
]

# Deployment-owned startup state. Uploading a package cannot change this list
# in a running request process. Candidate overrides are used only by the
# installer when it launches a separate migration/health process.
from pluginhost.artifacts import BundleError
from pluginhost.bootstrap import HOST_API, activate_import_path, bootstrap_runtime

SITEOS_PLUGIN_API_VERSION = HOST_API
SITEOS_PLUGIN_ROOT = Path(os.getenv('SITEOS_PLUGIN_ROOT', str(BASE_DIR / '.runtime/plugins')))
SITEOS_PLUGIN_TRUST_ROOTS_FILE = os.getenv('SITEOS_PLUGIN_TRUST_ROOTS_FILE') or None
SITEOS_PLUGIN_UPLOAD_ROOT = Path(os.getenv('SITEOS_PLUGIN_UPLOAD_ROOT', str(BASE_DIR / '.runtime/plugin-uploads')))
SITEOS_PLUGIN_DEPLOYMENT_OPERATOR_GROUPS = tuple(env_list('SITEOS_PLUGIN_DEPLOYMENT_OPERATOR_GROUPS', 'SiteOS System Admin'))
SITEOS_PLUGIN_CONTROL_PLANE_ONLY = env_bool('SITEOS_PLUGIN_CONTROL_PLANE_ONLY', '0')
SITEOS_SERVICE_CALLBACK_ORIGIN = os.getenv('SITEOS_SERVICE_CALLBACK_ORIGIN', '')
from pluginhost.service_install.client import deployment_config as service_install_config
try:
    globals().update(service_install_config(os.environ))
except ValueError:
    raise ImproperlyConfigured('服务安装代理配置无效。') from None
from pluginhost.service_connections.configuration import deployment_config, ConfigurationError
try:
    globals().update(deployment_config(os.environ))
except ConfigurationError:
    raise ImproperlyConfigured('服务连接的部署密钥或网络策略配置无效。') from None
try:
    candidate_generation = os.getenv('SITEOS_PLUGIN_CANDIDATE_GENERATION')
    SITEOS_PLUGIN_SNAPSHOT = None if SITEOS_PLUGIN_CONTROL_PLANE_ONLY else bootstrap_runtime(
        SITEOS_PLUGIN_ROOT, SITEOS_PLUGIN_TRUST_ROOTS_FILE, BASE_DIR / 'requirements.lock',
        candidate=int(candidate_generation) if candidate_generation is not None else None,
        host_api=HOST_API, source_root=BASE_DIR,
    )
    INSTALLED_APPS += list(activate_import_path(SITEOS_PLUGIN_SNAPSHOT))
except (BundleError, OSError, ValueError) as error:
    raise ImproperlyConfigured('插件运行环境校验失败；请由安装执行器核对恢复。') from error

MIDDLEWARE = [
    'console.response_policy.AdminResponsePolicyMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'pluginhost.runtime_gate.RuntimeGateMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'console.access.ConsoleAccessMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'siteos_admin.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'console.brand_context.brand_context',
            ],
        },
    },
]

WSGI_APPLICATION = 'siteos_admin.wsgi.application'


def database_config_from_url(database_url: str) -> dict:
    if not database_url:
        if os.getenv('SITEOS_ADMIN_DATABASE_HOST'):
            return {
                'ENGINE': 'django.db.backends.postgresql',
                'NAME': os.environ['SITEOS_ADMIN_DATABASE_NAME'],
                'USER': os.environ['SITEOS_ADMIN_DATABASE_USER'],
                'PASSWORD': secret_value('SITEOS_ADMIN_DATABASE_PASSWORD'),
                'HOST': os.environ['SITEOS_ADMIN_DATABASE_HOST'],
                'PORT': os.getenv('SITEOS_ADMIN_DATABASE_PORT', '5432'),
                'OPTIONS': {'sslmode': os.getenv('SITEOS_ADMIN_DATABASE_SSLMODE', 'disable')},
            }
        if not DEBUG:
            raise ImproperlyConfigured(
                'SITEOS_ADMIN_DATABASE_URL is required when DEBUG is disabled.'
            )
        return {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'admin.sqlite3',
        }

    parsed = urlparse(database_url)
    sslmode = os.getenv('SITEOS_ADMIN_DATABASE_SSLMODE', 'disable').strip() or 'disable'
    return {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': parsed.path.lstrip('/'),
        'USER': parsed.username or '',
        'PASSWORD': parsed.password or '',
        'HOST': parsed.hostname or '',
        'PORT': str(parsed.port or 5432),
        'OPTIONS': {'sslmode': sslmode},
    }


DATABASES = {
    'default': database_config_from_url(secret_value('SITEOS_ADMIN_DATABASE_URL')),
}

# Separate from consent and integration settings: restoration/demos are silent.
NEWCROWN_ALLOW_EXTERNAL_IO = env_bool('NEWCROWN_ALLOW_EXTERNAL_IO', '0')
NEWCROWN_RUN_SCHEDULED_TASKS = env_bool('NEWCROWN_RUN_SCHEDULED_TASKS', '0')

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LANGUAGE_CODE = 'zh-hans'
TIME_ZONE = 'Asia/Shanghai'
USE_I18N = True
USE_TZ = True

# Keep ordinary form/JSON parsing bounded and stream uploaded files to the
# temporary-file handler. Nginx applies tighter per-route request-body limits;
# endpoint services still enforce their own content and uncompressed-size caps.
DATA_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 1 * 1024 * 1024
DATA_UPLOAD_MAX_NUMBER_FIELDS = 1000
DATA_UPLOAD_MAX_NUMBER_FILES = 20

STATIC_URL = 'static/'
STATICFILES_DIRS = [BASE_DIR / 'static'] if (BASE_DIR / 'static').exists() else []
STATIC_ROOT = Path(os.getenv('SITEOS_ADMIN_STATIC_ROOT', BASE_DIR / 'staticfiles'))
SITEOS_ARTICLE_PREVIEW_ROOT = Path(
    os.getenv('SITEOS_ARTICLE_PREVIEW_ROOT', BASE_DIR / '.runtime' / 'article-previews')
)
SITEOS_ARTICLE_PREVIEW_ASSET_ROOT = Path(
    os.getenv('SITEOS_ARTICLE_PREVIEW_ASSET_ROOT', BASE_DIR.parent / 'website')
)
SITEOS_ARTICLE_RELEASE_ROOT = Path(
    os.getenv('SITEOS_ARTICLE_RELEASE_ROOT', BASE_DIR / '.runtime' / 'article-releases')
)
SITEOS_WEBSITE_SOURCE_ROOT = Path(
    os.getenv('SITEOS_WEBSITE_SOURCE_ROOT', BASE_DIR.parent / 'website')
)
SITEOS_WEBSITE_RELEASE_ROOT = Path(
    os.getenv('SITEOS_WEBSITE_RELEASE_ROOT', BASE_DIR / '.runtime' / 'website-releases')
)
SITEOS_WEBSITE_SERVING_ROOT = Path(
    os.getenv('SITEOS_WEBSITE_SERVING_ROOT', BASE_DIR / '.runtime' / 'website-serving')
)
SITEOS_PIXEL_CATALOG_PATH = Path(
    os.getenv('SITEOS_PIXEL_CATALOG_PATH', BASE_DIR / '.runtime' / 'pixel-pages.json')
)
SITEOS_ARTICLE_PUBLIC_ORIGIN = os.getenv(
    'SITEOS_ARTICLE_PUBLIC_ORIGIN', 'https://vorntek.example'
)
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

CSRF_TRUSTED_ORIGINS = env_list('SITEOS_ADMIN_CSRF_TRUSTED_ORIGINS')
secure_default = '0' if DEBUG else '1'
SECURE_SSL_REDIRECT = env_bool('SITEOS_ADMIN_SECURE_SSL_REDIRECT', secure_default)
SESSION_COOKIE_SECURE = env_bool('SITEOS_ADMIN_SESSION_COOKIE_SECURE', secure_default)
CSRF_COOKIE_SECURE = env_bool('SITEOS_ADMIN_CSRF_COOKIE_SECURE', secure_default)
SECURE_HSTS_SECONDS = int(
    os.getenv('SITEOS_ADMIN_SECURE_HSTS_SECONDS', '0' if DEBUG else '31536000')
)
SECURE_HSTS_INCLUDE_SUBDOMAINS = env_bool('SITEOS_ADMIN_SECURE_HSTS_INCLUDE_SUBDOMAINS')
SECURE_HSTS_PRELOAD = env_bool('SITEOS_ADMIN_SECURE_HSTS_PRELOAD')
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = 'Lax'
CSRF_COOKIE_SAMESITE = 'Lax'
X_FRAME_OPTIONS = 'DENY'
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = 'strict-origin-when-cross-origin'
if os.getenv('SITEOS_ADMIN_TRUST_X_FORWARDED_PROTO', '1') == '1':
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

EMAIL_BACKEND = os.getenv('SITEOS_EMAIL_BACKEND', 'django.core.mail.backends.smtp.EmailBackend')
EMAIL_HOST = os.getenv('SITEOS_EMAIL_HOST', 'localhost')
EMAIL_PORT = int(os.getenv('SITEOS_EMAIL_PORT', '25'))
EMAIL_HOST_USER = os.getenv('SITEOS_EMAIL_HOST_USER', '')
EMAIL_HOST_PASSWORD = secret_value('SITEOS_EMAIL_HOST_PASSWORD')
EMAIL_USE_TLS = env_bool('SITEOS_EMAIL_USE_TLS')
EMAIL_USE_SSL = env_bool('SITEOS_EMAIL_USE_SSL')
EMAIL_TIMEOUT = int(os.getenv('SITEOS_EMAIL_TIMEOUT', '8'))
DEFAULT_FROM_EMAIL = os.getenv('SITEOS_DEFAULT_FROM_EMAIL', 'website@vorntek.example')

SITEOS_ADMIN_PUBLIC_URL = os.getenv('SITEOS_ADMIN_PUBLIC_URL', 'http://localhost:8088/admin')
VORNTEK_BRAND_NAME = os.getenv('VORNTEK_BRAND_NAME', 'Vorntek')
SITEOS_LEAD_RATE_LIMIT_COUNT = int(os.getenv('SITEOS_LEAD_RATE_LIMIT_COUNT', '5'))
SITEOS_LEAD_RATE_LIMIT_MINUTES = int(os.getenv('SITEOS_LEAD_RATE_LIMIT_MINUTES', '10'))
SITEOS_LEAD_DUPLICATE_MINUTES = int(os.getenv('SITEOS_LEAD_DUPLICATE_MINUTES', '30'))
SITEOS_LEAD_REMINDER_HOURS = int(os.getenv('SITEOS_LEAD_REMINDER_HOURS', '4'))
SITEOS_LEAD_REMINDER_REPEAT_HOURS = int(os.getenv('SITEOS_LEAD_REMINDER_REPEAT_HOURS', '24'))
SITEOS_OUTBOX_CLAIM_TIMEOUT_MINUTES = int(os.getenv('SITEOS_OUTBOX_CLAIM_TIMEOUT_MINUTES', '5'))
SITEOS_WHATSAPP_ALLOW_LIVE_SEND = env_bool('SITEOS_WHATSAPP_ALLOW_LIVE_SEND', '0')
SITEOS_WHATSAPP_INLINE_MOCK_DISPATCH = env_bool('SITEOS_WHATSAPP_INLINE_MOCK_DISPATCH', '1')
SITEOS_WHATSAPP_HTTP_TIMEOUT_SECONDS = int(os.getenv('SITEOS_WHATSAPP_HTTP_TIMEOUT_SECONDS', '20'))
SITEOS_WHATSAPP_SEND_CLAIM_TIMEOUT_MINUTES = int(
    os.getenv('SITEOS_WHATSAPP_SEND_CLAIM_TIMEOUT_MINUTES', '5')
)
SITEOS_WHATSAPP_MEDIA_ROOT = Path(
    os.getenv('SITEOS_WHATSAPP_MEDIA_ROOT', BASE_DIR / '.runtime' / 'whatsapp-media')
)
SITEOS_WHATSAPP_MEDIA_MAX_BYTES = int(
    os.getenv('SITEOS_WHATSAPP_MEDIA_MAX_BYTES', str(25 * 1024 * 1024))
)
SITEOS_WHATSAPP_MEDIA_MAX_ATTEMPTS = int(
    os.getenv('SITEOS_WHATSAPP_MEDIA_MAX_ATTEMPTS', '5')
)

LOGIN_URL = '/admin/login/'
LOGIN_REDIRECT_URL = '/admin/'
LOGOUT_REDIRECT_URL = '/admin/login/'
