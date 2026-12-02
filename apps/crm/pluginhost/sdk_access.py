"""Public SDK authority: exact site, installed code and fresh principal grants."""
from dataclasses import dataclass

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db.models import Q

from .models import PluginAccessGrant, PluginSiteState


@dataclass(frozen=True)
class PluginContext:
    plugin_id: str
    site: object
    actor: object
    permissions: frozenset


def loaded_bundle(plugin_id):
    snapshot = getattr(settings, 'SITEOS_PLUGIN_SNAPSHOT', None)
    bundle = next((value for value in snapshot.bundles if value.plugin_id == plugin_id), None) if snapshot else None
    if bundle is None:
        raise PermissionDenied('插件代码未在当前进程加载。')
    return bundle


def require_enabled(plugin_id, site_id):
    bundle = loaded_bundle(plugin_id)
    state = PluginSiteState.objects.select_related('site', 'installation__artifact').filter(
        installation_id=plugin_id, site_id=site_id, site__enabled=True, enabled=True).first()
    if (state is None or state.installation.artifact_id is None
            or state.installation.artifact.package_sha256 != bundle.package_sha256):
        raise PermissionDenied('当前站点未启用此插件版本。')
    return state.site, bundle


def require_access(actor, plugin_id, site_id, permission=None):
    site, bundle = require_enabled(plugin_id, site_id)
    declared = frozenset(bundle.manifest['permissions'])
    if permission is not None and permission not in declared:
        raise PermissionDenied('插件未声明此权限。')
    principal = get_user_model().objects.filter(pk=getattr(actor, 'pk', None), is_active=True, is_staff=True).first()
    if principal is None:
        raise PermissionDenied('需要有效的后台账号。')
    global_operator = principal.is_superuser or principal.groups.filter(
        name__in=getattr(settings, 'SITEOS_PLUGIN_DEPLOYMENT_OPERATOR_GROUPS', ())).exists()
    if global_operator:
        granted = declared
    else:
        group_ids = principal.groups.values('pk')
        values = PluginAccessGrant.objects.filter(site_id=site.pk, installation_id=plugin_id, enabled=True).filter(
            Q(user_id=principal.pk) | Q(group_id__in=group_ids)).values_list('permissions', flat=True)
        granted = set()
        for value in values:
            if isinstance(value, list):
                granted.update(item for item in value if isinstance(item, str) and item in declared)
        granted = frozenset(granted)
    if (permission is not None and permission not in granted) or (permission is None and not global_operator and not granted):
        raise PermissionDenied('当前账号没有此站点的插件权限。')
    return PluginContext(plugin_id, site, principal, granted)
