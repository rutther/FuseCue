"""Explicit source-unit fixture; separate signed-package PG acceptance remains required."""
import os
from pathlib import Path
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'apps/crm'), str(ROOT/'plugins/siteos-conversations/src'), str(ROOT/'plugins/siteos-conversations/tests')]
os.environ.update(DJANGO_SETTINGS_MODULE='siteos_admin.settings', SITEOS_ADMIN_DEBUG='1',
                  SITEOS_ADMIN_SECRET_KEY='isolated-conversations-only', SITEOS_ADMIN_DATABASE_URL='', SITEOS_ADMIN_SECURE_SSL_REDIRECT='0')
with patch('dotenv.load_dotenv'):
    import django
    from django.conf import settings
    settings.DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}}
    settings.INSTALLED_APPS += ['siteos_conversations.apps.ConversationsConfig']
    settings.PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']
    django.setup()
from django.core.management import call_command
if '--makemigrations' in sys.argv:
    call_command('makemigrations', 'siteos_conversations', verbosity=1)
else:
    call_command('test', *(sys.argv[1:] or ['test_core']), verbosity=1, interactive=False)
