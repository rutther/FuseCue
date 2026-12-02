"""Minimal real host-model source fixture. Not a production/PG acceptance run."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'apps/crm'))
sys.path.insert(0, str(ROOT / 'plugins/siteos-conversations-connector/src'))
from django.conf import settings
settings.configure(SECRET_KEY='isolated-host-connector-not-a-vault-key',
    INSTALLED_APPS=['django.contrib.auth', 'django.contrib.contenttypes', 'django.contrib.sessions',
                    'sitecore', 'marketing', 'pluginhost.apps.PluginHostConfig',
                    'siteos_conversation_connector.apps.ConversationConnectorConfig'],
    DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}},
    DEFAULT_AUTO_FIELD='django.db.models.BigAutoField', USE_TZ=True,
    SITEOS_PLUGIN_SNAPSHOT=None, SITEOS_PLUGIN_DEPLOYMENT_OPERATOR_GROUPS=(),
    SITEOS_SERVICE_CONNECTOR_TEST=True,
    ROOT_URLCONF='pluginhost.tests.connector_urls', ALLOWED_HOSTS=['testserver'],
    MIDDLEWARE=['django.contrib.sessions.middleware.SessionMiddleware', 'django.middleware.csrf.CsrfViewMiddleware',
                'django.contrib.auth.middleware.AuthenticationMiddleware'],
    TEMPLATES=[{'BACKEND': 'django.template.backends.django.DjangoTemplates', 'APP_DIRS': True}])
import django
django.setup()
from django.core.management import call_command
if '--makemigrations' in sys.argv:
    call_command('makemigrations', 'pluginhost', verbosity=1)
else:
    call_command('test', *(sys.argv[1:] or ['pluginhost.tests.test_service_transport']), verbosity=2, interactive=False)
