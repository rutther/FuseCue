"""Initialize an owned empty database. Secrets arrive on stdin, never argv."""
import hashlib
import json
import re
import sys
import uuid

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from identity.models import Workspace, Membership, ServiceInstallation


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate field')
        result[key] = value
    return result


class Command(BaseCommand):
    help = 'Initialize one independent service from a private JSON document on stdin.'

    def handle(self, **options):
        try:
            body = sys.stdin.read(16385)
            if len(body.encode('utf-8')) > 16384:
                raise ValueError('Oversized initialization')
            payload = json.loads(body, object_pairs_hook=unique_object)
            fields = {'operation_id', 'instance_id', 'release_digest', 'username', 'password', 'workspace_name', 'workspace_slug'}
            if not isinstance(payload, dict) or set(payload) != fields or any(not isinstance(v, str) for v in payload.values()):
                raise ValueError('Invalid fields')
            operation_id = uuid.UUID(payload['operation_id'])
            if (not re.fullmatch('[A-Za-z0-9._-]{1,100}', payload['instance_id'])
                    or not re.fullmatch('[a-f0-9]{64}', payload['release_digest'])
                    or not re.fullmatch('[A-Za-z0-9_@.+-]{1,150}', payload['username'])
                    or not re.fullmatch('[a-z0-9_-]{1,120}', payload['workspace_slug'])
                    or not 1 <= len(payload['workspace_name'].strip()) <= 120
                    or not 12 <= len(payload['password']) <= 1000):
                raise ValueError('Invalid values')
            identity = {key: value for key, value in payload.items() if key != 'password'}
            fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()
        except (ValueError, TypeError, UnicodeError):
            raise CommandError('初始化输入无效；请核对字段和凭据要求。') from None
        User = get_user_model()
        with transaction.atomic():
            if connection.vendor == 'postgresql':
                with connection.cursor() as cursor:
                    cursor.execute('SELECT pg_advisory_xact_lock(%s,%s)', (1397314629, 1129270867))
            previous = ServiceInstallation.objects.select_for_update().filter(pk=1).first()
            if previous:
                if previous.operation_id != operation_id or previous.fingerprint != fingerprint:
                    raise CommandError('此数据库已由另一个安装计划初始化。')
                self.stdout.write(json.dumps({'initialized': True, 'replayed': True}))
                return
            if User.objects.exists() or Workspace.objects.exists():
                raise CommandError('数据库已有业务身份，拒绝覆盖初始化。')
            user = User(username=payload['username'], is_staff=True, is_superuser=False)
            try:
                user.full_clean(exclude=['password'])
                validate_password(payload['password'], user=user)
            except ValidationError:
                raise CommandError('初始化账号或密码不满足安全要求。') from None
            user.set_password(payload['password'])
            user.save()
            workspace = Workspace.objects.create(name=payload['workspace_name'].strip(), slug=payload['workspace_slug'])
            Membership.objects.create(workspace=workspace, user=user, role='admin')
            ServiceInstallation.objects.create(id=1, operation_id=operation_id, instance_id=payload['instance_id'],
                    release_digest=payload['release_digest'], fingerprint=fingerprint, workspace=workspace)
        self.stdout.write(json.dumps({'initialized': True, 'replayed': False}))
