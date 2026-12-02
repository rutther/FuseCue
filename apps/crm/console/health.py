from django.db import connection
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from pluginhost.runtime_gate import runtime_status
from siteos_admin.release import release_version


@never_cache
@require_GET
def healthz(request):
    version = release_version()
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
            cursor.fetchone()
        runtime = runtime_status()
    except Exception:
        return JsonResponse(
            {
                'status': 'unavailable',
                'service': 'vorntek-crm',
                'version': version,
                'database': 'unavailable',
            },
            status=503,
        )
    return JsonResponse(
        {'status': 'ok' if runtime['ready'] else 'transition', 'service': 'vorntek-crm',
         'version': version, 'database': 'ok', 'plugins': runtime},
        status=200 if runtime['ready'] else 503,
    )
