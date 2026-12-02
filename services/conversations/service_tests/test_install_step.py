from io import StringIO
import json
from unittest.mock import patch,Mock
from django.core.management import call_command,CommandError
from django.test import SimpleTestCase,override_settings


@override_settings(CONVERSATIONS_INSTANCE_ID='owned-step',CONVERSATIONS_RELEASE_DIGEST='a'*64)
class InstallStepInputTests(SimpleTestCase):
    def test_observe_reads_real_older_epoch_without_weakening_exact_inspect(self):
        body={'operation_id':'11111111-2222-4333-8444-555555555555','instance_id':'owned-step',
              'release_digest':'a'*64,'epoch':3,'action':'observe'}
        db=Mock(vendor='postgresql');db.get_autocommit.return_value=True
        row={**{key:body[key] for key in ('operation_id','instance_id','release_digest')},'epoch':1}
        fence=Mock();fence.inspect.return_value=row
        out=StringIO()
        with patch('identity.management.commands.install_step.connection',db),patch('identity.management.commands.install_step.PostgresInstallFence',return_value=fence),patch('sys.stdin',StringIO(json.dumps(body))):
            call_command('install_step',stdout=out,stderr=StringIO())
        self.assertEqual(json.loads(out.getvalue())['inspection'],row)
        fence.bootstrap.assert_not_called();fence.advance.assert_not_called();fence.recover.assert_not_called()
        for action,epoch in (('observe',4),('inspect',1)):
            fence.inspect.return_value={**row,'epoch':epoch}
            with patch('identity.management.commands.install_step.connection',db),patch('identity.management.commands.install_step.PostgresInstallFence',return_value=fence),patch('sys.stdin',StringIO(json.dumps({**body,'action':action}))):
                with self.assertRaises(CommandError):call_command('install_step',stdout=StringIO(),stderr=StringIO())

    def test_invalid_identity_extra_or_duplicate_fields_cannot_reach_database(self):
        base={'operation_id':'11111111-2222-4333-8444-555555555555','instance_id':'owned-step',
              'release_digest':'a'*64,'epoch':1,'action':'migrate'}
        variants=[{**base,'instance_id':'foreign'},{**base,'release_digest':'b'*64},
                  {**base,'epoch':True},{**base,'action':'shell'},{**base,'action':'review'},
                  {**base,'initialization':{'password':'private-canary-do-not-output'}}]
        bodies=[json.dumps(value) for value in variants]
        bodies+=['{"action":"migrate","action":"initialize"}',json.dumps({'secret':'private-canary-do-not-output'})]
        for body in bodies:
            with self.subTest(body_hash=len(body)),patch('sys.stdin',StringIO(body)):
                with self.assertRaises(CommandError) as caught:
                    call_command('install_step',stdout=StringIO(),stderr=StringIO())
                self.assertNotIn('private-canary',str(caught.exception))
