"""Serve only signed UI assets, with the same fresh authority as plugin pages."""
from django.http import Http404, HttpResponse
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from .execution_scope import execution_scope, PluginRuntimeUnavailable
from .sdk_access import require_access, loaded_bundle

TYPES = {'.css': 'text/css; charset=utf-8', '.js': 'application/javascript; charset=utf-8',
         '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp',
         '.woff2': 'font/woff2'}


def asset_url(context, asset_path):
    return reverse('plugin_admin:' + context.plugin_id + ':_asset', kwargs={'site_id': context.site.pk, 'asset_path': asset_path})


@never_cache
@require_safe
def asset_view(request, *, plugin_id, site_id, asset_path):
    if (not isinstance(asset_path, str) or not asset_path.startswith('assets/') or '\\' in asset_path
            or any(part in ('', '.', '..') for part in asset_path.split('/'))):
        raise Http404
    content_type = TYPES.get('.' + asset_path.rsplit('.', 1)[-1].lower())
    if content_type is None:
        raise Http404
    try:
        with execution_scope():
            require_access(request.user, plugin_id, site_id)
            bundle = loaded_bundle(plugin_id)
            if asset_path not in bundle.file_names:
                raise Http404
            data = bundle.file_bytes(asset_path)
            if len(data) > 2 * 1024 * 1024:
                raise Http404
            response = HttpResponse(data, content_type=content_type)
            response['X-Content-Type-Options'] = 'nosniff'
            return response
    except PluginRuntimeUnavailable:
        response = HttpResponse(status=503)
        response['Retry-After'] = '5'
        return response
