"""Shared execution fence for plugin requests and future registered workers."""
from contextlib import contextmanager
import uuid

from django.conf import settings
from django.db import connection, transaction

from .candidate_steps import SCHEMA_LOCK
from .models import PluginControl


class PluginRuntimeUnavailable(RuntimeError):
    pass


@contextmanager
def execution_scope(*, mode='transaction'):
    if mode == 'service':
        with service_execution_scope():
            yield
        return
    if mode != 'transaction':
        raise PluginRuntimeUnavailable('插件执行模式无效。')
    with transaction.atomic():
        if connection.vendor == 'postgresql':
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_try_advisory_xact_lock_shared(%s,%s)', SCHEMA_LOCK)
                if not cursor.fetchone()[0]:
                    raise PluginRuntimeUnavailable('插件正在更新，请稍后重试。')
        elif not (settings.DEBUG and connection.vendor == 'sqlite'
                  and getattr(settings, 'SITEOS_PLUGIN_SYNTHETIC_SQLITE', False)):
            raise PluginRuntimeUnavailable('插件执行环境不可用。')
        if PluginControl.objects.filter(pk='deployment', busy_operation__isnull=False).exists():
            raise PluginRuntimeUnavailable('插件维护操作正在执行，请稍后重试。')
        yield


@contextmanager
def service_execution_scope():
    """Hold the schema fence on a dedicated autocommit PG session.

    The request connection can commit an OAuth claim before network IO.
    Closing the dedicated session releases the shared lock even on exceptions.
    """
    if connection.in_atomic_block or not connection.get_autocommit():
        raise PluginRuntimeUnavailable('远程插件请求不能包在宿主事务内。')
    fence = None
    try:
        if connection.vendor == 'postgresql':
            fence = connection.copy(alias='service-fence-' + uuid.uuid4().hex)
            fence.settings_dict['AUTOCOMMIT'] = True
            fence.settings_dict['CONN_MAX_AGE'] = 0
            fence.settings_dict['OPTIONS'].pop('pool', None)
            with fence.cursor() as cursor:
                cursor.execute('SELECT pg_try_advisory_lock_shared(%s,%s)', SCHEMA_LOCK)
                if not cursor.fetchone()[0]:
                    raise PluginRuntimeUnavailable('插件正在更新，请稍后重试。')
        elif not (settings.DEBUG and connection.vendor == 'sqlite'
                  and getattr(settings, 'SITEOS_PLUGIN_SYNTHETIC_SQLITE', False)):
            raise PluginRuntimeUnavailable('插件执行环境不可用。')
        if PluginControl.objects.filter(pk='deployment', busy_operation__isnull=False).exists():
            raise PluginRuntimeUnavailable('插件维护操作正在执行，请稍后重试。')
        yield
    finally:
        if fence is not None:
            fence.close()
