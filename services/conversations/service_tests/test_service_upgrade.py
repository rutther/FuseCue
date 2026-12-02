"""Fixed command boundaries; source tests are not actual PG upgrade proof."""
from contextlib import nullcontext
from io import StringIO
import importlib.util
import json
from unittest.mock import Mock,patch
import uuid

from django.core.management import call_command,CommandError
from django.test import SimpleTestCase,override_settings


@override_settings(CONVERSATIONS_INSTANCE_ID='owned-upgrade',CONVERSATIONS_RELEASE_DIGEST='b'*64)
class UpgradeCommandTests(SimpleTestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('identity.management.commands.service_upgrade'),
            'Signed upgrades need a fixed command with closed private stdin')
        self.value={'request_id':str(uuid.uuid4()),'installation_id':str(uuid.uuid4()),
            'instance_id':'owned-upgrade','from_release':'a'*64,'to_release':'b'*64,
            'from_epoch':3,'to_epoch':4,'schema_hash':'c'*64,'contract_hash':'d'*64,
            'mode':'upgrade','reverts':None}

    def test_malformed_foreign_identity_or_wrong_driver_never_opens_database(self):
        cases=[json.dumps({**self.value,**change}) for change in ({'instance_id':'foreign'},
            {'password':'secret-upgrade-canary'},{'to_release':'f'*64},{'to_epoch':True})]
        cases+=['{"mode":"upgrade","mode":"rollback"}',' '*16385]
        for body in cases:
            with self.subTest(length=len(body)),patch('sys.stdin',StringIO(body)),\
                    patch('identity.management.commands.service_upgrade.connection') as db:
                with self.assertRaises(CommandError) as caught:
                    call_command('service_upgrade',stdout=StringIO(),stderr=StringIO())
                db.ensure_connection.assert_not_called()
                self.assertNotIn('canary',str(caught.exception))

    def invoke(self,*,inspect=False,state=False,lineage=None,schema='c'*64,raw_changed=False):
        db=Mock(vendor='postgresql');db.get_autocommit.return_value=True
        raw=object();db.connection=raw;db.execute_wrapper.return_value=nullcontext()
        driver=Mock();driver.fence.guard=Mock()
        expected={'request_id':self.value['request_id'],'replayed':inspect}
        def action(*,validate_schema):
            self.assertEqual(validate_schema(object() if raw_changed else raw),schema)
            return expected
        driver.inspect.side_effect=action;driver.apply.side_effect=action;driver.inspect_state.side_effect=action
        out=StringIO()
        with patch('sys.stdin',StringIO(json.dumps(self.value))),\
                patch('identity.management.commands.service_upgrade.connection',db),\
                patch('identity.management.commands.service_upgrade.PostgresReleaseTransition',return_value=driver) as constructor,\
                patch('identity.management.commands.service_upgrade.baked_schema_fingerprint',return_value=schema),\
                patch('identity.install_review.inspect_lineage',return_value=lineage or {
                    'migrations_complete':True,'physical_footprint_checked':True}) as checked:
            call_command('service_upgrade',inspect=inspect,**({'inspect_state':True} if state else {}),stdout=out,stderr=StringIO())
        constructor.assert_called_once()
        self.assertIs(constructor.call_args.args[0],raw)
        checked.assert_called_once_with(db)
        db.execute_wrapper.assert_called_once_with(driver.fence.guard)
        selected='inspect_state' if state else 'inspect' if inspect else 'apply'
        getattr(driver,selected).assert_called_once()
        for name in ('inspect_state','inspect','apply'):
            if name!=selected:getattr(driver,name).assert_not_called()
        result=json.loads(out.getvalue())
        self.assertEqual(result['observation' if state else 'transition'],expected)
        self.assertEqual((result['status'],result['action']),('observed','inspect-state') if state else
            ('completed','inspect' if inspect else 'apply'))

    def test_apply_and_read_only_original_receipt_use_same_guarded_session(self):
        self.invoke();self.invoke(inspect=True)

    def test_explicit_state_uses_its_own_readonly_native_method_and_response(self):
        self.invoke(state=True)

    def test_ambiguous_inspect_options_refuse_before_database_access(self):
        with patch('sys.stdin',StringIO(json.dumps(self.value))),\
                patch('identity.management.commands.service_upgrade.connection') as db:
            with self.assertRaises(CommandError):
                call_command('service_upgrade',inspect=True,inspect_state=True,stdout=StringIO(),stderr=StringIO())
            db.ensure_connection.assert_not_called()

    def test_incomplete_migrations_schema_mismatch_or_reconnected_session_refuses(self):
        for arguments in ({'lineage':{'migrations_complete':False,'physical_footprint_checked':True}},
                {'lineage':{'migrations_complete':True,'physical_footprint_checked':False}},
                {'schema':'e'*64},{'raw_changed':True}):
            with self.subTest(case=list(arguments)),self.assertRaises(CommandError):self.invoke(**arguments)

    def test_explicit_rollback_uses_the_current_signed_driver_not_unsupported_old_image(self):
        self.value.update(mode='rollback',reverts=str(uuid.uuid4()),from_release='b'*64,to_release='a'*64)
        self.invoke()
