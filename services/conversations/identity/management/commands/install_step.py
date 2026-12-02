"""Fixed install steps on one fenced PG session; private input only on stdin.

No automatic resume/epoch advance. A deployment coordinator must authorize
that explicit action after resource, credentials and migration-lineage review.
"""
from io import StringIO
import json
import sys

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand,CommandError
from django.db import connection

from tools.service_deployer.installation_fence import PostgresInstallFence
from .initialize_service import unique_object


class Command(BaseCommand):
    requires_system_checks=[]

    def handle(self,**options):
        try:
            body=sys.stdin.read(16385)
            if len(body.encode('utf-8'))>16384:raise ValueError('Oversized input')
            value=json.loads(body,object_pairs_hook=unique_object)
            common={'operation_id','instance_id','release_digest','action','epoch'}
            action=value.get('action') if isinstance(value,dict) else None
            extra={'previous_epoch','receipt'} if action=='recover' else {'previous_epoch'} if action=='advance' else {'initialization'} if action in ('initialize','review') else set()
            if (not isinstance(value,dict) or set(value)!=common|extra
                    or action not in ('bootstrap','migrate','initialize','advance','inspect','observe','review','recover')
                    or value.get('instance_id')!=settings.CONVERSATIONS_INSTANCE_ID
                    or value.get('release_digest')!=settings.CONVERSATIONS_RELEASE_DIGEST
                    or type(value.get('epoch')) is not int or value['epoch']<=0):
                raise ValueError('Invalid step contract')
            initialization=None
            if action in ('initialize','review'):
                initialization=value['initialization']
                if (not isinstance(initialization,dict)
                        or set(initialization)!={'username','password','workspace_name','workspace_slug'}
                        or any(not isinstance(item,str) for item in initialization.values())):
                    raise ValueError('Invalid initializer')
            if connection.vendor!='postgresql' or not connection.get_autocommit():
                raise ValueError('Dedicated PG management session required')
            connection.ensure_connection()
            identity={key:value[key] for key in ('operation_id','instance_id','release_digest')}
            fence=PostgresInstallFence(connection.connection,**identity)
            review=recovery=inspection=None
            if action=='review':
                from identity.install_review import inspect_installation
                review=inspect_installation(connection,fence,value['epoch'],identity,initialization)
            elif action=='recover':recovery=fence.recover(value['previous_epoch'],value['epoch'],value['receipt'])
            elif action=='bootstrap':fence.bootstrap(value['epoch'])
            elif action=='advance':fence.advance(value['previous_epoch'],value['epoch'])
            elif action=='inspect':
                row=fence.inspect()
                if row['epoch']!=value['epoch']:raise ValueError('Stale inspection')
            elif action=='observe':
                inspection=fence.inspect()
                if inspection['epoch']>value['epoch']:raise ValueError('Unexpected future epoch')
            else:
                with fence.step(value['epoch']),connection.execute_wrapper(fence.guard):
                    if action=='migrate':
                        call_command('migrate',database='default',interactive=False,verbosity=0,stdout=StringIO(),stderr=StringIO())
                        from tools.service_deployer.business_admission import ensure_admission
                        ensure_admission(connection.connection,create=True)
                    else:
                        # This command is a dedicated single-threaded CLI, not
                        # a Web request. Reuse the initializer's exact private
                        # document contract without exposing argv/passwords.
                        previous=sys.stdin
                        try:
                            sys.stdin=StringIO(json.dumps({**identity,**initialization}))
                            call_command('initialize_service',stdout=StringIO(),stderr=StringIO())
                        finally:sys.stdin=previous
        except Exception:
            raise CommandError('安装数据库步骤未完成；请核对原任务、数据库代次和部署记录。') from None
        result={'status':'completed','action':action,'epoch':value['epoch'],**identity}
        if review is not None:result['review']=review
        if recovery is not None:result['recovery']=recovery
        if inspection is not None:result['inspection']=inspection
        self.stdout.write(json.dumps(result))
