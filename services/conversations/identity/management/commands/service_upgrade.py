"""Fixed compatible upgrade/receipt inspection; private closed input on stdin.

No migration SQL, filesystem path, runtime image, credential or arbitrary action
is accepted. The deployment worker first verifies signed image/source admission,
stops the exact old application and binds this command to its original request.
"""
import json
import sys

from django.conf import settings
from django.core.management.base import BaseCommand,CommandError
from django.db import connection

from tools.service_deployer.release_transition import PostgresReleaseTransition
from tools.service_deployer.upgrade_contract import parse_transition,baked_schema_fingerprint
from tools.service_deployer.migration_plan import parse_migration_transition,load_migration_plan,baked_requires_online


class Command(BaseCommand):
    requires_system_checks = []

    def add_arguments(self,parser):
        actions=parser.add_mutually_exclusive_group()
        actions.add_argument('--inspect',action='store_true',help='Only inspect the original committed receipt')
        actions.add_argument('--inspect-state',action='store_true',help='Explicit readonly original native before/after observation')

    def handle(self,**options):
        try:
            if options['inspect'] and options['inspect_state']:
                raise ValueError('Only one fixed observation mode is allowed')
            body=sys.stdin.read(65537)
            evolution=None
            try:
                transition=parse_transition(body)
            except ValueError:
                evolution=parse_migration_transition(body)
                transition=evolution.transition
            driver_release = transition.to_release if transition.mode=='upgrade' else transition.from_release
            if (transition.instance_id!=settings.CONVERSATIONS_INSTANCE_ID
                    or driver_release!=settings.CONVERSATIONS_RELEASE_DIGEST):
                raise ValueError('Wrong signed driver or instance')
            if evolution is None and transition.mode=='upgrade' and baked_requires_online(settings.BASE_DIR):
                raise ValueError('Online reader cannot bypass its source-bound preparation plan')
            schema_hash = baked_schema_fingerprint(settings.BASE_DIR)
            if schema_hash!=transition.schema_hash:
                raise ValueError('Baked schema differs from admitted contract')
            plan=load_migration_plan(settings.BASE_DIR,evolution) if evolution is not None else None
            if connection.vendor!='postgresql' or not connection.get_autocommit():
                raise ValueError('Dedicated PG owner session required')
            connection.ensure_connection()
            raw = connection.connection
            driver = PostgresReleaseTransition(raw,transition)

            def validate_schema(actual):
                from identity.install_review import inspect_lineage
                if actual is not raw or connection.connection is not raw:
                    raise ValueError('Original PG session changed')
                with connection.execute_wrapper(driver.fence.guard):
                    lineage = inspect_lineage(connection)
                if not (lineage.get('migrations_complete') is True
                        and lineage.get('physical_footprint_checked') is True):
                    raise ValueError('Physical schema or applied migration history differs')
                return schema_hash

            if plan is None:
                action = driver.inspect_state if options['inspect_state'] else driver.inspect if options['inspect'] else driver.apply
                result = action(validate_schema=validate_schema)
            else:
                from identity.migration_transition import DjangoMigrationTransition
                adapter=DjangoMigrationTransition(connection,driver,plan,envelope=evolution)
                action=adapter.inspect_state if options['inspect_state'] else adapter.inspect if options['inspect'] else adapter.apply
                result=action()
        except Exception:
            # Never expose SQL, DSN, stdin or raw database diagnostics to Web/job
            # logs. Unknown command results are reconciled by the original UUID.
            raise CommandError('版本切换或原回执核对未完成；请保留原任务并核对部署记录。') from None
        self.stdout.write(json.dumps({'status':'observed','action':'inspect-state','observation':result}
            if options['inspect_state'] else {'status':'completed',
                'action':'inspect' if options['inspect'] else 'apply','transition':result}))
