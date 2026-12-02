import json
import logging
import sqlite3
from pathlib import Path

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from . import host_monitor_store as store
from .access import SYSTEM_ROLES, primary_role_label, user_has_any_role
from .navigation import build_navigation

log = logging.getLogger(__name__)


def root_for(request):
    if not request.user.is_active or not user_has_any_role(request.user, SYSTEM_ROLES):
        raise PermissionDenied
    return Path(getattr(settings,'HOST_MONITOR_ROOT',store.DEFAULT_ROOT))


@login_required
@never_cache
@require_GET
def dashboard(request):
    root_for(request)
    return render(request,'console/v2/pages/host_monitor.html',dict(
        nav_items=build_navigation('system_monitor',request.user),
        console_role_label=primary_role_label(request.user),preview_site_url='/'))


@login_required
@never_cache
@require_GET
def resources(request):
    root = root_for(request)
    window = request.GET.get('minutes','5')
    if window not in ('5','15','60'):
        return JsonResponse({'error':'时间范围无效。'},status=400)
    try:
        return JsonResponse(store.series(root,int(window)))
    except (sqlite3.Error,OSError):
        log.exception('Host monitor samples unavailable')
        return JsonResponse({'error':'暂时无法读取宿主机样本。'},status=503)


@login_required
@never_cache
@require_http_methods(['GET','POST'])
def configuration(request):
    root = root_for(request)
    try:
        if request.method=='POST':
            if request.content_type!='application/json' or len(request.body)>1024:
                return JsonResponse({'error':'设置格式不正确。'},status=400)
            data = json.loads(request.body)
            if not isinstance(data, dict):
                raise ValueError('设置格式不正确。')
            config = store.configure(root,data.get('revision'),data.get('interval'),data.get('hours'),request.user.pk)
        else:
            config = store.policy(root)
        return JsonResponse(dict(settings=config,records=store.audit(root)))
    except store.Conflict as exc:
        return JsonResponse({'error':str(exc)},status=409)
    except (ValueError,UnicodeError):
        return JsonResponse({'error':'采样设置无效。'},status=400)
    except (sqlite3.Error,OSError):
        log.exception('Host monitor settings unavailable')
        return JsonResponse({'error':'暂时无法读取或保存设置。'},status=503)
