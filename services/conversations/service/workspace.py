"""Standalone route/auth/render adapter over the same domain pages and commands."""
from functools import wraps
import hashlib
from pathlib import Path
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse
from django.shortcuts import render
from django.urls import path, reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods
from identity.access import context_for
from siteos_conversations import views


def page(view, methods=('GET',)):
    @never_cache
    @login_required
    @require_http_methods(methods)
    @wraps(view)
    def wrapped(request, site_id, **kwargs):
        context = context_for(request.user, site_id)
        return view(request, context=context, **kwargs)
    return wrapped


def render_page(request, *, context, route_name, title, template, values, styles, scripts):
    if route_name=='runtime':
        values={**values,'delivery_recovery_url':reverse('conversations:delivery_recovery',kwargs={'site_id':context.site.pk})}
    navigation = [{'label': label, 'url': reverse('conversations:' + name, kwargs={'site_id': context.site.pk}),
                   'active': name == route_name} for name, label, permission in (
        ('inbox', '收件箱', 'conversations.read'), ('accounts', '渠道账号', 'conversations.manage'),
        ('teams', '团队规则', 'conversations.manage'), ('runtime', '运行记录', 'conversations.manage'),
        ('api_clients', 'API 客户端', 'conversations.admin'))
        if permission in context.permissions]
    return render(request, 'service/workspace.html', {**values, 'workspace': context.site,
            'navigation': navigation, 'content_template': template, 'page_title': title,
            'asset_version': settings.CONVERSATIONS_RELEASE_DIGEST or 'source',
            'preview_label': getattr(settings, 'CONVERSATIONS_PREVIEW_LABEL', '')})


@require_GET
def asset(request, filename):
    types = {'workspace.css': 'text/css; charset=utf-8', 'workspace.js': 'text/javascript; charset=utf-8'}
    if filename not in types:
        raise Http404
    path = Path(settings.CONVERSATIONS_ASSET_ROOT) / filename
    if not path.is_file() or path.is_symlink():
        raise Http404
    body = path.read_bytes()
    response = HttpResponse(body, content_type=types[filename])
    response['ETag'] = '"' + hashlib.sha256(body).hexdigest() + '"'
    response['Cache-Control'] = 'no-cache, must-revalidate'
    return response


from serviceauth import clients
from . import channel_admin, template_admin, media_admin,recovery_admin

urlpatterns = [path('inbox/', page(views.inbox), name='inbox'),
    path('accounts/', page(channel_admin.accounts, ('GET', 'POST')), name='accounts'),
    path('accounts/new/', page(channel_admin.create, ('GET', 'POST')), name='account_create'),
    path('accounts/<int:account_id>/templates/', page(template_admin.templates, ('GET', 'POST')), name='templates'),
    path('conversations/<int:conversation_id>/template/', page(template_admin.compose, ('GET', 'POST')), name='template_compose'),
    path('attachments/<int:attachment_id>/', page(media_admin.attachment, ('GET', 'POST')), name='attachment'),
    path('teams/', page(views.teams, ('GET', 'POST')), name='teams'),
    path('runtime/', page(views.runtime), name='runtime'),
    path('runtime/delivery/',page(recovery_admin.recovery,('GET','POST')),name='delivery_recovery'),
    path('runtime/delivery/<uuid:receipt_key>/',page(recovery_admin.recovery,('GET','POST')),name='delivery_recovery_detail'),
    path('conversations/<int:conversation_id>/command/', page(views.command, ('POST',)), name='command'),
    path('api-clients/', page(clients.index), name='api_clients'),
    path('api-clients/new/', page(clients.create, ('GET', 'POST')), name='api_client_create'),
    path('api-clients/<uuid:key>/', page(clients.detail, ('GET', 'POST')), name='api_client')]
