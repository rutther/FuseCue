"""Two real OS processes compete for one committed PG media quota."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from django.db import connection
from django.test import TransactionTestCase, override_settings
from identity.models import MediaQuota, MediaUpload
from siteos_conversations import api
from service_tests.test_workspace import WorkspaceFixture


@unittest.skipUnless(connection.vendor == 'postgresql' and os.name == 'posix', 'Actual Linux PG required')
class MediaConcurrencyTests(WorkspaceFixture, TransactionTestCase):
    def test_two_independent_processes_cannot_both_spend_the_same_capacity(self):
        message = api.add_note(self.context, self.thread.pk, body='Concurrent synthetic upload',
                              expected_revision=self.thread.revision, idempotency_key='concurrent-note')
        with tempfile.TemporaryDirectory() as directory:
            Path(directory).chmod(0o700)
            environment = {**os.environ, 'CONVERSATIONS_DB_NAME': connection.settings_dict['NAME'],
                'CONVERSATIONS_MEDIA_ROOT': directory, 'CONVERSATIONS_MEDIA_WORKSPACE_QUOTA': '64',
                'CONVERSATIONS_MEDIA_FILE_LIMIT': '64', 'CONVERSATIONS_MEDIA_HEADROOM_BYTES': '0'}
            # -c does not inherit test-runner sys.path injections. Only approved
            # source paths are explicitly passed; no credentials in argv/output.
            code = '''import sys,os,time,json,hashlib
sys.path[:0]=json.loads(os.environ['MEDIA_TEST_PATHS'])
os.environ.setdefault('DJANGO_SETTINGS_MODULE','service.settings')
import django;django.setup()
from django.contrib.auth import get_user_model
from identity.access import context_for
from service.media import reserve,MediaCapacityError
context=context_for(get_user_model().objects.get(pk=int(sys.argv[1])),int(sys.argv[2]))
time.sleep(max(0,float(sys.argv[5])-time.time()))
try:
 row=reserve(context,int(sys.argv[3]),key=sys.argv[4],filename='synthetic.bin',content_type='application/octet-stream',size_bytes=40,sha256=hashlib.sha256(b'x'*40).hexdigest())
 result={'state':'reserved','id':str(row.pk)}
except MediaCapacityError:result={'state':'refused'}
print(json.dumps(result))
'''
            environment['MEDIA_TEST_PATHS'] = json.dumps([p for p in sys.path if p])
            start = str(time.time() + 2)
            def run(key):
                return subprocess.run([sys.executable, '-B', '-c', code, str(self.user.pk),
                    str(self.workspace.pk), str(message.pk), key, start], env=environment,
                    capture_output=True, text=True, timeout=60)
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(run, ('process-a', 'process-b')))
            self.assertEqual([p.returncode for p in results], [0, 0],
                             'Independent quota process failed; inspect isolated harness')
            self.assertEqual(sorted(json.loads(p.stdout)['state'] for p in results), ['refused', 'reserved'])
            quota = MediaQuota.objects.get(workspace=self.workspace)
            self.assertEqual((quota.used_bytes, quota.reserved_bytes), (0, 40))
            self.assertEqual(MediaUpload.objects.count(), 1)
            self.assertEqual(list(Path(directory).iterdir()), [])
