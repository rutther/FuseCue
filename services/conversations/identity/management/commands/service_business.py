"""Fixed private channel pause/observation/restore for an original upgrade.

No business OAuth, Web-selected SQL, shell, account IDs or new switch values.
The trusted deployment worker owns process fencing and current authorization.
"""
import json
import sys

from django.conf import settings
from django.core.management.base import BaseCommand,CommandError
from django.db import connection

from tools.service_deployer.business_maintenance import PostgresBusinessMaintenance,parse_business_input
from tools.service_deployer.upgrade_contract import baked_schema_fingerprint
from tools.service_deployer.migration_plan import parse_migration_transition,load_migration_plan,baked_requires_online


class Command(BaseCommand):
    requires_system_checks=[]

    def add_arguments(self,parser):
        actions=parser.add_mutually_exclusive_group()
        for name in ('close','pause','inspect','restore'):
            actions.add_argument('--'+name,action='store_true')

    def handle(self,**options):
        try:
            chosen=[name for name in ('close','pause','inspect','restore') if options.get(name) is True]
            if len(chosen)!=1:raise ValueError('One fixed action is required')
            body=sys.stdin.read(65537);evolution=None
            try:
                transition,compensation=parse_business_input(body)
            except ValueError:
                evolution=parse_migration_transition(body)
                transition,compensation=evolution.transition,None
            if compensation is not None and chosen[0] in ('close','pause'):
                raise ValueError('A reverse transition cannot pause original switches again')
            driver_release=transition.to_release if transition.mode=='upgrade' else transition.from_release
            if (transition.instance_id!=settings.CONVERSATIONS_INSTANCE_ID
                    or driver_release!=settings.CONVERSATIONS_RELEASE_DIGEST):
                raise ValueError('Wrong instance or signed driver')
            if evolution is None and transition.mode=='upgrade' and baked_requires_online(settings.BASE_DIR):
                raise ValueError('Online business maintenance requires its original plan envelope')
            schema=baked_schema_fingerprint(settings.BASE_DIR)
            if schema!=transition.schema_hash or connection.vendor!='postgresql' or not connection.get_autocommit():
                raise ValueError('Dedicated owner session and exact source schema required')
            plan=load_migration_plan(settings.BASE_DIR,evolution) if evolution is not None else None
            connection.ensure_connection();raw=connection.connection
            driver=PostgresBusinessMaintenance(raw,transition,compensation=compensation)

            def validate(actual):
                from identity.install_review import inspect_lineage
                if actual is not raw or connection.connection is not raw:
                    raise ValueError('Original fenced session changed')
                with connection.execute_wrapper(driver.fence.guard):
                    lineage=inspect_lineage(connection)
                if (lineage.get('migrations_complete') is not True
                        or lineage.get('physical_footprint_checked') is not True):
                    raise ValueError('Migration history or physical schema mismatch')
                return schema

            if plan is None:
                result=getattr(driver,chosen[0])(validate_schema=validate)
            else:
                from identity.migration_transition import DjangoMigrationTransition
                result=getattr(driver,chosen[0])(validate_schema=DjangoMigrationTransition(connection,driver,plan,envelope=evolution).validate)
        except Exception:
            raise CommandError('业务维护或原开关核对未完成；保留原任务，不自动取消或重发消息。') from None
        self.stdout.write(json.dumps({'maintenance':result}))
