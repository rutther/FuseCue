"""Fixed one-batch command boundaries; real PG proof is a separate suite."""
from contextlib import nullcontext
from dataclasses import replace
from io import StringIO
import importlib.util
import json
import uuid
from unittest.mock import Mock,patch

from django.core.management import call_command,CommandError
from django.test import SimpleTestCase,override_settings

from tools.service_deployer.migration_plan import MigrationTransition
from tools.service_deployer.upgrade_contract import ReleaseTransition
from tools.service_deployer.online_copy_contract import OnlineCopySpec
from tools.service_deployer.online_copy_protocol import OnlineCopyRequest,checkpoint_digest


@override_settings(CONVERSATIONS_INSTANCE_ID='owned-online-command',CONVERSATIONS_RELEASE_DIGEST='b'*64)
class OnlineCopyCommandTests(SimpleTestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('identity.management.commands.service_online_copy'),
            'Online preparation needs a fixed one-batch signed command')
        self.t=ReleaseTransition(str(uuid.uuid4()),str(uuid.uuid4()),'owned-online-command',
            'a'*64,'b'*64,1,2,'c'*64,'d'*64,'upgrade',None)
        self.envelope=MigrationTransition(self.t,'owned-copy','e'*64,3,self.t.contract_hash)
        self.spec=OnlineCopySpec(self.t.request_id,'owned-step',self.t.installation_id,self.t.instance_id,
            self.t.from_release,self.t.to_release,self.t.from_epoch,'e'*64,
            'owned_data','id','name','copied_name',2,4)
        self.request=OnlineCopyRequest(self.envelope,str(uuid.uuid4()),'begin',0,checkpoint_digest(self.spec,None))

    def test_malformed_or_foreign_input_is_refused_before_database_connection(self):
        body=json.loads(self.request.document())
        for changed in ({'sql':'private-copy-canary'},{'step_index':True},{'action':'shell'},
                {'expected_checkpoint':None},{'job_id':'not-uuid'}):
            with self.subTest(changed=changed),patch('sys.stdin',StringIO(json.dumps({**body,**changed}))),\
                    patch('identity.management.commands.service_online_copy.connection') as db:
                with self.assertRaises(CommandError) as caught:call_command('service_online_copy',stdout=StringIO())
                db.ensure_connection.assert_not_called();self.assertNotIn('canary',str(caught.exception))
        with override_settings(CONVERSATIONS_RELEASE_DIGEST='f'*64),patch('sys.stdin',StringIO(self.request.document().decode())),\
                patch('identity.management.commands.service_online_copy.connection') as db:
            with self.assertRaises(CommandError):call_command('service_online_copy',stdout=StringIO())
            db.ensure_connection.assert_not_called()

    def test_fixed_dispatch_runs_one_selected_step_and_one_bounded_action_only(self):
        for action in ('begin','batch','inspect'):
            request=replace(self.request,action=action,expected_checkpoint=None if action=='inspect' else self.request.expected_checkpoint)
            state={'operation_id':self.t.request_id,'step_id':self.spec.step_id,'source_epoch':1,
                'cursor':2 if action=='batch' else 0,'upper_bound':5,'rounds':0,
                'copied_rows':2 if action=='batch' else 0,'status':'copying','updated_rows':2 if action=='batch' else 0}
            db=Mock(vendor='postgresql');db.get_autocommit.return_value=True;db.connection=object()
            driver=Mock();driver.fence.step.return_value=nullcontext()
            copier=Mock();copier.spec=self.spec;getattr(copier,action).return_value=state
            untouched=Mock();adapter=Mock(copies=(copier,untouched));adapter.validate.return_value='c'*64
            out=StringIO();module='identity.management.commands.service_online_copy.'
            with self.subTest(action=action),patch('sys.stdin',StringIO(request.document().decode())),\
                    patch(module+'connection',db),patch(module+'baked_schema_fingerprint',return_value='c'*64),\
                    patch(module+'load_migration_plan',return_value={'schema_version':2,'phase':'online-copy'}),\
                    patch(module+'online_copy_specs',return_value=(self.spec,)),\
                    patch(module+'PostgresReleaseTransition',return_value=driver),\
                    patch(module+'DjangoMigrationTransition',return_value=adapter):
                call_command('service_online_copy',stdout=out)
            expected={} if action=='inspect' else {'expected_checkpoint':request.expected_checkpoint}
            getattr(copier,action).assert_called_once_with(**expected)
            for other in {'begin','batch','inspect'}-{action}:getattr(copier,other).assert_not_called()
            self.assertEqual(untouched.mock_calls,[]);driver.apply.assert_not_called()
            driver._quiescent.assert_not_called();adapter.validate.assert_called_once_with(db.connection)
            self.assertEqual(json.loads(out.getvalue())['job_id'],request.job_id)


if __name__=='__main__':import unittest;unittest.main()
