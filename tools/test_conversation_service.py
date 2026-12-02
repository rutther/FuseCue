"""Source-only service tests. This is not PG, installer or production acceptance."""
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'services/conversations'),
               str(ROOT / 'plugins/siteos-conversations/src'),
               str(ROOT / 'plugins/siteos-whatsapp/src')]
os.environ.update(DJANGO_SETTINGS_MODULE='service.settings', CONVERSATIONS_TEST_SQLITE='1',
                  CONVERSATIONS_ASSET_ROOT=str(ROOT / 'plugins/siteos-conversations/assets'),
                  CONVERSATIONS_SECRET_KEY='isolated-tests-not-for-deployment')
import django
django.setup()
from django.core.management import call_command
call_command('test', *(sys.argv[1:] or ['service_tests']), verbosity=2, interactive=False)
