"""Deterministic ownership and durable random credentials, without PG imports."""
import hmac
import re
import secrets
import uuid


def postgres_credentials(vault, cluster_id, operation_id, instance_id):
    operation = uuid.UUID(str(operation_id))
    if (not re.fullmatch('[A-Za-z0-9_-]{1,80}', cluster_id)
            or not re.fullmatch('[A-Za-z0-9._-]{1,100}', instance_id)):
        raise ValueError('数据库目标身份无效。')
    prefix = 'conv_' + operation.hex[:24]
    marker = hmac.digest(vault.key, f'{cluster_id}:{operation}:{instance_id}'.encode(), 'sha256').hex()
    values = vault.get_or_create(f'postgres:{cluster_id}:{operation}', lambda: {
        'database': prefix, 'migrator': prefix + '_m', 'runtime': prefix + '_r', 'marker': marker,
        'migrator_password': secrets.token_urlsafe(40), 'runtime_password': secrets.token_urlsafe(40)})
    if (set(values) != {'database', 'migrator', 'runtime', 'marker', 'migrator_password', 'runtime_password'}
            or values.get('marker') != marker or values.get('database') != prefix
            or values.get('migrator') != prefix + '_m' or values.get('runtime') != prefix + '_r'
            or any(not isinstance(values.get(key), str) or not 32 <= len(values[key]) <= 512
                   for key in ('migrator_password', 'runtime_password'))):
        raise ValueError('已保存数据库凭据与部署不匹配。')
    return values
