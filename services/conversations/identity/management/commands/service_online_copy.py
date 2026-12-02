"""One source-baked preparation step under the original upgrade identity.

The Root worker owns current authority and exact child lifetime. This command
does not loop across batches, pause business, change epochs or publish a reader.
Its expected checkpoint is checked inside the data/checkpoint transaction.
"""
import json
import sys

from django.conf import settings
from django.core.management.base import BaseCommand,CommandError
from django.db import connection

from identity.migration_transition import DjangoMigrationTransition
from tools.service_deployer.migration_plan import load_migration_plan,online_copy_specs
from tools.service_deployer.online_copy_protocol import parse_online_copy_request,online_copy_result
from tools.service_deployer.release_transition import PostgresReleaseTransition
from tools.service_deployer.upgrade_contract import baked_schema_fingerprint


class Command(BaseCommand):
    requires_system_checks=[]

    def handle(self,**options):
        try:
            request=parse_online_copy_request(sys.stdin.read(65537));t=request.envelope.transition
            if (t.instance_id!=settings.CONVERSATIONS_INSTANCE_ID
                    or t.to_release!=settings.CONVERSATIONS_RELEASE_DIGEST
                    or baked_schema_fingerprint(settings.BASE_DIR)!=t.schema_hash):
                raise ValueError('Wrong original instance, signed reader or schema')
            plan=load_migration_plan(settings.BASE_DIR,request.envelope)
            specs=online_copy_specs(settings.BASE_DIR,request.envelope)
            if plan['schema_version']!=2 or plan['phase']!='online-copy' or request.step_index>=len(specs):
                raise ValueError('Not a source-baked online preparation step')
            if connection.vendor!='postgresql' or not connection.get_autocommit():
                raise ValueError('Dedicated PG owner session required')
            connection.ensure_connection();raw=connection.connection
            driver=PostgresReleaseTransition(raw,t)
            adapter=DjangoMigrationTransition(connection,driver,plan,envelope=request.envelope)
            with driver.fence.step(t.from_epoch):adapter.validate(raw)
            copier=adapter.copies[request.step_index]
            state=(copier.inspect() if request.action=='inspect'
                else getattr(copier,request.action)(expected_checkpoint=request.expected_checkpoint))
            result=online_copy_result(request,copier.spec,state)
        except Exception:
            # A missing reply may follow a committed batch. Do not claim it did
            # not execute; the original exact child/checkpoint must be observed.
            raise CommandError('在线复制子任务未取得明确回执；保留原任务并核对原检查点，不自动重放。') from None
        self.stdout.write(json.dumps(result))
