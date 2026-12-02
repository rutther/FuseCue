"""Deployment-only one-off job; does not print credentials or accept argv secrets."""
import json
import re
import sys
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from tools.service_deployer.postgres import PostgresProvisioner
from .initialize_service import unique_object


class Command(BaseCommand):
    requires_system_checks = []

    def handle(self, **options):
        try:
            body = sys.stdin.read(16385)
            payload = json.loads(body, object_pairs_hook=unique_object)
            if (len(body.encode()) > 16384 or not isinstance(payload, dict)
                    or set(payload) not in ({'admin_password', 'values', 'marker_key', 'operation_id', 'instance_id'},
                                           {'admin_password', 'values', 'marker_key', 'operation_id', 'instance_id','mode'})
                    or payload.get('mode','prepare') not in ('prepare','inspect')
                    or not isinstance(payload['admin_password'], str) or not 32 <= len(payload['admin_password']) <= 512
                    or not isinstance(payload['marker_key'], str) or not re.fullmatch('[a-f0-9]{64}', payload['marker_key'])
                    or not isinstance(payload['values'], dict)):
                raise ValueError('Invalid deployment input')
            class InputVault:
                key = bytes.fromhex(payload['marker_key'])
                def get_or_create(self, label, factory):
                    return payload['values']
                def get(self,label):
                    return payload['values']
            target=settings.DATABASES['default']
            provisioner = PostgresProvisioner({'host': target['HOST'], 'port': target.get('PORT') or 5432, 'user': 'postgres',
                    'dbname': 'postgres', 'password': payload['admin_password']}, 'managed', InputVault())
            if payload.get('mode')=='inspect':
                result=provisioner.inspect(payload['operation_id'],payload['instance_id'])
                self.stdout.write(json.dumps({'status':'inspected','inspection':result}))
            else:
                result=provisioner.prepare(payload['operation_id'],payload['instance_id'])
                self.stdout.write(json.dumps({'status': 'prepared', 'database': result['database']}))
        except Exception:
            raise CommandError('独立数据库准备未完成，请在部署端核对。') from None
