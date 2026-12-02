"""Service-only mutation guard; root maintenance details never leave PostgreSQL."""
from contextlib import contextmanager

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import connection,transaction,DatabaseError
from django.http import JsonResponse


class MaintenanceUnavailable(PermissionDenied):
    pass


def admission_state():
    if connection.vendor=='sqlite':
        return True if getattr(settings,'CONVERSATIONS_SOURCE_TESTS',False) is True else None
    if connection.vendor!='postgresql':return None
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT public.siteos_conversation_admission()')
            row=cursor.fetchone()
        if isinstance(row,(tuple,list)) and len(row)==1 and type(row[0]) is bool:return row[0]
        return None
    except DatabaseError:return None


def allowed():
    return admission_state() is True


@contextmanager
def command_guard(kind):
    if kind not in ('write','receive','send'):raise ValueError('Unknown business admission kind')
    with transaction.atomic():
        require_available()
        yield


def require_available():
    if not allowed():raise MaintenanceUnavailable('会话服务维护中，请保留原操作标识后重试。')


def unavailable():
    response=JsonResponse({'error':{'code':'maintenance_in_progress',
        'detail':'会话服务维护中，尚未接受本次写入。请保留原操作标识后重试。'}},status=503)
    response['Retry-After']='30';response['Cache-Control']='no-store'
    return response


class BusinessMaintenanceMiddleware:
    def __init__(self,get_response):self.get_response=get_response

    def __call__(self,request):
        if (request.method not in ('GET','HEAD','OPTIONS') and request.path.startswith(
                ('/api/v1/workspaces/','/app/workspaces/')) and not allowed()):
            return unavailable()
        return self.get_response(request)

    def process_exception(self,request,exception):
        if isinstance(exception,MaintenanceUnavailable):return unavailable()
