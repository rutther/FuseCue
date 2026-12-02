"""Database-free installer Django runtime, separate from the business service."""
import os
import hashlib
from pathlib import Path
from django.core.exceptions import ImproperlyConfigured

SECRET_KEY = os.environ.get('CONVERSATIONS_INSTALLER_SECRET_KEY', '')
if len(SECRET_KEY) < 24:
    raise ImproperlyConfigured('Configure the installer signing secret outside the database.')
DEBUG = False
INSTALLED_APPS = []
DATABASES = {}
ALLOWED_HOSTS = ['127.0.0.1', 'localhost']
ROOT_URLCONF = 'tools.service_deployer.web'
MIDDLEWARE = ['django.middleware.security.SecurityMiddleware', 'django.middleware.common.CommonMiddleware',
              'django.middleware.csrf.CsrfViewMiddleware', 'django.middleware.clickjacking.XFrameOptionsMiddleware']
TEMPLATES = [{'BACKEND': 'django.template.backends.django.DjangoTemplates',
              'DIRS': [Path(__file__).parent / 'templates'], 'APP_DIRS': False, 'OPTIONS': {'context_processors': ['django.template.context_processors.request']}}]
CSRF_COOKIE_HTTPONLY = True
CSRF_COOKIE_SECURE = True
LANGUAGE_CODE = 'zh-hans'
USE_TZ = True
X_FRAME_OPTIONS = 'DENY'
SECURE_CONTENT_TYPE_NOSNIFF = True
DATA_UPLOAD_MAX_MEMORY_SIZE = 32768
_cookie_scope = hashlib.sha256(os.environ.get('CONVERSATIONS_INSTALLER_INSTANCE_ID', 'uninitialized-installer').encode()).hexdigest()[:12]
CSRF_COOKIE_NAME = 'cvi_' + _cookie_scope + '_csrf'
INSTALLER_SESSION_COOKIE_NAME = 'cvi_' + _cookie_scope + '_session'
