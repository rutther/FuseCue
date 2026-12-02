import secrets
from django.conf import settings
from django.db import DatabaseError, connection
from django.db.migrations.executor import MigrationExecutor
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from identity.models import ServiceInstallation
from .business_admission import admission_state


@never_cache
@require_GET
def ready(request):
    token = settings.CONVERSATIONS_HEALTH_TOKEN
    authorization = request.headers.get('Authorization', '')
    if not token or not secrets.compare_digest(authorization, 'Bearer ' + token):
        return JsonResponse({'error': 'forbidden'}, status=403)
    try:
        executor = MigrationExecutor(connection)
        pending = executor.migration_plan(executor.loader.graph.leaf_nodes())
        installation = ServiceInstallation.objects.select_related('workspace').filter(pk=1, workspace__enabled=True).first()
        if (pending or installation is None
                or installation.instance_id != settings.CONVERSATIONS_INSTANCE_ID
                or installation.release_digest != settings.CONVERSATIONS_RELEASE_DIGEST):
            return JsonResponse({'status': 'not_ready'}, status=503)
        if admission_state() is None:
            return JsonResponse({'status':'not_ready'},status=503)
    except DatabaseError:
        return JsonResponse({'status': 'not_ready'}, status=503)
    return JsonResponse({'status': 'ready', 'instance_id': installation.instance_id,
                         'release_digest': installation.release_digest})
