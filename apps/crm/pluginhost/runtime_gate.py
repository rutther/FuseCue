"""Fresh process readiness and host-only recovery, never live app mutation."""
from django.conf import settings
from django.http import JsonResponse

from .models import PluginControl


def runtime_status():
    snapshot = getattr(settings, 'SITEOS_PLUGIN_SNAPSHOT', None)
    control_only = getattr(settings, 'SITEOS_PLUGIN_CONTROL_PLANE_ONLY', False)
    active = PluginControl.objects.select_related('active_generation').filter(pk='deployment').first()
    generation = active.active_generation if active else None
    loaded = snapshot.number if snapshot else None
    digest = snapshot.manifest_sha256 if snapshot else None
    ready = (not control_only and loaded == (generation.pk if generation else None)
             and digest == (generation.manifest_sha256 if generation else None))
    return {'ready': ready, 'generation': loaded, 'manifest_sha256': digest,
            'mode': 'control' if control_only else 'normal'}


class RuntimeGateMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path_info
        if path == '/healthz/':
            return self.get_response(request)
        if getattr(settings, 'SITEOS_PLUGIN_CONTROL_PLANE_ONLY', False):
            # Normal authentication/RBAC/CSRF still apply downstream. Plugin
            # pages from uploaded code cannot register under these host routes.
            if path in ('/admin/login/', '/admin/logout/') or path.startswith(('/admin/system/plugins/', '/static/')):
                return self.get_response(request)
        elif runtime_status()['ready']:
            return self.get_response(request)
        response = JsonResponse({'error': 'plugin_runtime_transition', 'message': '系统正在切换运行版本，请稍后重试。'}, status=503)
        response['Retry-After'] = '5'
        response['Cache-Control'] = 'no-store'
        return response
