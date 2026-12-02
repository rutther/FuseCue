"""Closed service command; actual PG switch behavior is tested separately."""
from contextlib import nullcontext
from io import StringIO
import importlib.util
import json
import uuid
from dataclasses import replace
from unittest.mock import Mock,patch

from django.core.management import call_command,CommandError
from django.test import SimpleTestCase,override_settings


@override_settings(CONVERSATIONS_INSTANCE_ID='owned-business',CONVERSATIONS_RELEASE_DIGEST='b'*64)
class ServiceBusinessCommandTests(SimpleTestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('identity.management.commands.service_business'),
            'Maintenance switches require a fixed signed service command')
        self.value={'request_id':str(uuid.uuid4()),'installation_id':str(uuid.uuid4()),
            'instance_id':'owned-business','from_release':'a'*64,'to_release':'b'*64,
            'from_epoch':1,'to_epoch':2,'schema_hash':'c'*64,'contract_hash':'d'*64,
            'mode':'upgrade','reverts':None}

    def test_invalid_scope_extra_fields_or_conflicting_actions_refuse_before_database(self):
        for change in ({'instance_id':'foreign'},{'to_release':'f'*64},{'from_epoch':True},
                {'sql':'private-business-canary'}):
            with self.subTest(change=list(change)),patch('sys.stdin',StringIO(json.dumps({**self.value,**change}))),\
                    patch('identity.management.commands.service_business.connection') as db:
                with self.assertRaises(CommandError) as caught:
                    call_command('service_business',pause=True,stdout=StringIO(),stderr=StringIO())
                db.ensure_connection.assert_not_called()
                self.assertNotIn('canary',str(caught.exception))

    def test_fixed_actions_use_same_raw_session_and_guarded_physical_lineage(self):
        for action in ('close','pause','inspect','restore'):
            db=Mock(vendor='postgresql');db.get_autocommit.return_value=True
            raw=object();db.connection=raw;db.execute_wrapper.return_value=nullcontext()
            primitive=Mock();primitive.fence.guard=Mock()
            def invoke(*,validate_schema):
                self.assertEqual(validate_schema(raw),'c'*64)
                with self.assertRaises(ValueError):validate_schema(object())
                return {'state':action}
            getattr(primitive,action).side_effect=invoke
            output=StringIO()
            with self.subTest(action=action),patch('sys.stdin',StringIO(json.dumps(self.value))),\
                    patch('identity.management.commands.service_business.connection',db),\
                    patch('identity.management.commands.service_business.baked_schema_fingerprint',return_value='c'*64),\
                    patch('identity.management.commands.service_business.PostgresBusinessMaintenance',return_value=primitive) as ctor,\
                    patch('identity.install_review.inspect_lineage',return_value={
                        'migrations_complete':True,'physical_footprint_checked':True}):
                call_command('service_business',**{action:True},stdout=output,stderr=StringIO())
                self.assertIs(ctor.call_args.args[0],raw)
                self.assertEqual(json.loads(output.getvalue()),{'maintenance':{'state':action}})
                db.execute_wrapper.assert_called_once_with(primitive.fence.guard)
                for name in ('close','pause','inspect','restore'):
                    if name!=action:getattr(primitive,name).assert_not_called()

    def test_missing_or_multiple_actions_refuse_and_no_schema_bypass(self):
        for actions in ({},{'close':True,'pause':True},{'pause':True,'restore':True},{'inspect':True,'restore':True}):
            with self.subTest(actions=actions),patch('sys.stdin',StringIO(json.dumps(self.value))),\
                    patch('identity.management.commands.service_business.connection') as db:
                with self.assertRaises(CommandError):
                    call_command('service_business',**actions,stdout=StringIO(),stderr=StringIO())
                db.ensure_connection.assert_not_called()

    def test_compensation_restore_passes_both_exact_transitions_and_cannot_pause(self):
        from tools.service_deployer.business_maintenance import business_input
        from tools.service_deployer.upgrade_contract import ReleaseTransition
        original=ReleaseTransition(**self.value)
        reverse=replace(original,request_id=str(uuid.uuid4()),from_release=original.to_release,
            to_release=original.from_release,from_epoch=2,to_epoch=3,mode='rollback',reverts=original.request_id)
        for action in ('restore','inspect','close','pause'):
            db=Mock(vendor='postgresql');db.get_autocommit.return_value=True
            primitive=Mock();primitive.restore.return_value={'state':'restored'};primitive.inspect.return_value={'state':'restored'}
            with self.subTest(action=action),patch('sys.stdin',StringIO(business_input(original,reverse).decode())),\
                    patch('identity.management.commands.service_business.connection',db),\
                    patch('identity.management.commands.service_business.baked_schema_fingerprint',return_value='c'*64),\
                    patch('identity.management.commands.service_business.PostgresBusinessMaintenance',return_value=primitive) as ctor:
                if action in ('close','pause'):
                    with self.assertRaises(CommandError):call_command('service_business',**{action:True},stdout=StringIO())
                    db.ensure_connection.assert_not_called();ctor.assert_not_called()
                else:
                    call_command('service_business',**{action:True},stdout=StringIO())
                    self.assertEqual(ctor.call_args.kwargs,{'compensation':reverse})
