"""Installed workspaces in the one canonical sidebar; no per-plugin host edits."""
from collections import defaultdict

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.urls import reverse

from .models import PluginAccessGrant, PluginSiteState
from .sdk import registry


def navigation_entries(actor, *, active_route='', site_id=None):
    loaded = {pid: item for pid, item in registry().items() if item.bundle.manifest['navigation']}
    if not loaded:
        return []
    user = get_user_model().objects.filter(pk=getattr(actor, 'pk', None), is_active=True, is_staff=True).first()
    if user is None:
        return []
    global_operator = user.is_superuser or user.groups.filter(
        name__in=getattr(settings, 'SITEOS_PLUGIN_DEPLOYMENT_OPERATOR_GROUPS', ())).exists()
    grants = defaultdict(set)
    if not global_operator:
        rows = PluginAccessGrant.objects.filter(enabled=True, installation_id__in=loaded).filter(
            Q(user_id=user.pk) | Q(group_id__in=user.groups.values('pk'))).values_list('site_id', 'installation_id', 'permissions')
        for scope_site, pid, permissions in rows:
            if isinstance(permissions, list):
                grants[scope_site, pid].update(value for value in permissions if isinstance(value, str))
    states = PluginSiteState.objects.filter(enabled=True, site__enabled=True, installation_id__in=loaded,
                                           installation__artifact__isnull=False)
    if site_id is not None:
        states = states.filter(site_id=site_id)
    scopes = defaultdict(list)
    for scope_site, pid, digest in states.order_by('site_id').values_list('site_id', 'installation_id', 'installation__artifact__package_sha256'):
        if digest == loaded[pid].bundle.package_sha256:
            scopes[pid].append(scope_site)
    result = []
    for pid, item in loaded.items():
        routes = {route.name: route for route in item.definition.routes if route.kind == 'admin'}
        visible = []
        for scope_site in scopes[pid]:
            visible = []
            for entry in item.bundle.manifest['navigation']:
                route = routes.get(entry['route'].rsplit(':', 1)[-1])
                if route is None or (not global_operator and route.permission not in grants[scope_site, pid]):
                    continue
                visible.append({'key': 'plugin:' + pid + ':' + entry['key'], 'label': entry['label'], 'description': '',
                                'icon': entry['icon'], 'href': reverse(entry['route'], kwargs={'site_id': scope_site}),
                                'active': entry['route'] == active_route, '_source_key': entry['key']})
            if visible:
                break  # Deterministic first permitted site; explicit site never falls back elsewhere.
        roots = []
        for entry in visible:
            parent = next((row for row in roots if entry['_source_key'].startswith(row['_source_key'] + '.')), None)
            if parent is None:
                roots.append(entry)
                entry['children'] = []
            else:
                parent['children'].append(entry)
                parent['active'] = parent['active'] or entry['active']
        for root in roots:
            root.pop('_source_key')
            for child in root['children']:
                child.pop('_source_key')
            result.append(root)
    return result
