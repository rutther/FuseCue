"""Version 1 public declarations for installed Django business plugins.

AppConfig.get_plugin_definition() returns declarations only. Its import and
construction must not perform database writes, network IO or start workers.
"""
from dataclasses import dataclass
from functools import lru_cache, wraps
from functools import partial
import re
from types import MappingProxyType

from django.apps import apps
from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.db import transaction
from django.http import JsonResponse, HttpResponseNotAllowed
from django.urls import include, path
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.cache import never_cache

from .sdk_access import require_access, require_enabled
from .execution_scope import execution_scope, PluginRuntimeUnavailable

API_VERSION = '1.1.0'


@dataclass(frozen=True)
class Route:
    name: str
    path: str
    view: object
    permission: str = ''
    methods: tuple = ('GET',)
    kind: str = 'admin'
    webhook: bool = False
    execution: str = 'transaction'


@dataclass(frozen=True)
class Capability:
    name: str
    handler: object
    kind: str = 'service'


@dataclass(frozen=True)
class PluginDefinition:
    plugin_id: str
    routes: tuple = ()
    capabilities: tuple = ()


@dataclass(frozen=True)
class LoadedPlugin:
    bundle: object
    definition: PluginDefinition


def _invalid():
    raise ImproperlyConfigured('插件SDK声明与受信制品不一致。')


def build_registry(snapshot, configurations):
    if snapshot is None:
        return MappingProxyType({})
    result = {}
    configs = {type(cfg).__module__ + '.' + type(cfg).__qualname__: cfg for cfg in configurations}
    for bundle in snapshot.bundles:
        definitions = []
        owners = []
        for entry in bundle.manifest['django_apps']:
            cfg = configs.get(entry)
            if cfg is None:
                _invalid()
            owners.append(cfg.name)
            provider = getattr(cfg, 'get_plugin_definition', None)
            if provider is not None:
                if not callable(provider):
                    _invalid()
                definitions.append(provider())
        if len(definitions) > 1:
            _invalid()
        definition = definitions[0] if definitions else PluginDefinition(bundle.plugin_id)
        if (not isinstance(definition, PluginDefinition) or definition.plugin_id != bundle.plugin_id
                or not isinstance(definition.routes, tuple) or len(definition.routes) > 256
                or not isinstance(definition.capabilities, tuple) or len(definition.capabilities) > 256):
            _invalid()
        names, route_names = set(), set()
        for route in definition.routes:
            if (not isinstance(route, Route) or not re.fullmatch(r'[a-z][a-z0-9_]{0,79}', route.name)
                    or route.name in route_names or route.kind not in ('admin', 'api')
                    or not isinstance(route.path, str) or len(route.path) > 300
                    or route.path.startswith('/') or '..' in route.path
                    or route.path.startswith('resources/')
                    or not re.fullmatch(r'[A-Za-z0-9_/<:>.-]*', route.path)
                    or not callable(route.view) or not isinstance(route.methods, tuple) or not route.methods
                    or len(set(route.methods)) != len(route.methods)
                    or any(method not in ('GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE') for method in route.methods)
                    or type(route.webhook) is not bool
                    or route.execution not in ('transaction', 'service')
                    or (route.webhook and route.execution == 'service')
                    or (route.webhook and (route.kind != 'api' or route.permission))
                    or (not route.webhook and route.permission not in bundle.manifest['permissions'])
                    or not any(getattr(route.view, '__module__', '').startswith(owner + '.') for owner in owners)):
                _invalid()
            # site_id is supplied by the host URL, never overridden by a plugin
            # converter or by payload/header tenant selection.
            if 'site_id' in re.findall(r'<(?:[a-z]+:)?([A-Za-z_][A-Za-z0-9_]*)>', route.path):
                _invalid()
            route_names.add(route.name)
        for capability in definition.capabilities:
            if (not isinstance(capability, Capability) or capability.name in names
                    or capability.kind not in ('service', 'task') or not callable(capability.handler)
                    or not any(getattr(capability.handler, '__module__', '').startswith(owner + '.') for owner in owners)):
                _invalid()
            names.add(capability.name)
        if names != set(bundle.manifest['capabilities']):
            _invalid()
        expected_routes = {'plugin_admin:' + bundle.plugin_id + ':' + route.name
                           for route in definition.routes if route.kind == 'admin' and '<' not in route.path}
        if any(item['route'] not in expected_routes for item in bundle.manifest['navigation']):
            _invalid()
        result[bundle.plugin_id] = LoadedPlugin(bundle, definition)
    return MappingProxyType(result)


@lru_cache(maxsize=1)
def _registry(number, digest):
    return build_registry(settings.SITEOS_PLUGIN_SNAPSHOT, apps.get_app_configs())


def registry():
    snapshot = getattr(settings, 'SITEOS_PLUGIN_SNAPSHOT', None)
    return _registry(snapshot.number, snapshot.manifest_sha256) if snapshot else MappingProxyType({})


def guarded_route(plugin_id, route):
    @wraps(route.view)
    def view(request, site_id, **kwargs):
        allowed_methods = route.methods + (('HEAD',) if 'GET' in route.methods and 'HEAD' not in route.methods else ())
        if request.method not in allowed_methods:
            return HttpResponseNotAllowed(allowed_methods)
        try:
            if route.webhook:
                with execution_scope():
                    site, _ = require_enabled(plugin_id, site_id)
                    # Channel code verifies the provider signature and account.
                    return route.view(request, site=site, **kwargs)
            if not request.user.is_authenticated:
                return (redirect_to_login(request.get_full_path()) if route.kind == 'admin'
                        else JsonResponse({'error': 'authentication_required'}, status=401))
            scope = execution_scope(mode='service') if route.execution == 'service' else execution_scope()
            with scope:
                context = require_access(request.user, plugin_id, site_id, route.permission)
                request.plugin_context = context
                return route.view(request, context=context, **kwargs)
        except PluginRuntimeUnavailable:
            response = JsonResponse({'error': 'plugin_maintenance'}, status=503)
            response['Retry-After'] = '5'
            return response
        except PermissionDenied:
            if route.webhook:
                response = JsonResponse({'error': 'receiver_unavailable'}, status=503)
                response['Retry-After'] = '60'
                return response
            raise
    # wraps() must not inherit a plugin view's accidental CSRF exemption.
    view = never_cache(view)
    if route.execution == 'service':
        view = transaction.non_atomic_requests(view)
    view.csrf_exempt = False
    return csrf_exempt(view) if route.webhook else view


def urlpatterns(kind):
    if kind not in ('admin', 'api'):
        _invalid()
    patterns = []
    for plugin_id, loaded in registry().items():
        children = [path(route.path, guarded_route(plugin_id, route), name=route.name)
                    for route in loaded.definition.routes if route.kind == kind]
        if kind == 'admin' and any(name.startswith('assets/') for name in loaded.bundle.file_names):
            from .assets import asset_view
            children.insert(0, path('resources/<path:asset_path>', partial(asset_view, plugin_id=plugin_id), name='_asset'))
        if children:
            patterns.append(path(plugin_id + '/sites/<int:site_id>/',
                                 include((children, plugin_id), namespace=plugin_id)))
    return patterns
