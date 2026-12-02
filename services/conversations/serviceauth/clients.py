"""Local admin UI. Never stores the one-time client secret in a session or URL."""
import uuid
from functools import wraps
from django.core import signing
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from identity.access import context_for
from siteos_conversations.api import CommandConflict
from .config import resource_uri
from .forms import RegistrationForm, GrantForm, ClientActionForm
from .models import Application, WorkspaceGrant
from .policy import register_client, set_grant, update_client

SALT = 'conversations.local-client-registration.v1'


def local_admin(view):
    @wraps(view)
    def wrapped(request, *, context, **kwargs):
        # API Bearer middleware never authenticates these local management routes.
        context = context_for(request.user, context.site.pk)
        context.authorize('conversations.admin')
        response = view(request, context=context, **kwargs)
        response['Referrer-Policy'] = 'same-origin'
        return response
    return wrapped


def render(request, context, template, **values):
    from service.workspace import render_page
    return render_page(request, context=context, route_name='api_clients', title='API 客户端',
        template='service/auth/' + template, values=values, styles=[], scripts=[])


def applications(context):
    return Application.objects.filter(workspace_grants__workspace=context.site).defer('client_secret').order_by('name', 'pk')


def form_initial(grant):
    return {'scopes': grant.scopes, 'all_inboxes': grant.all_inboxes,
            'inbox_ids': grant.inbox_ids, 'enabled': grant.enabled, 'expected_revision': grant.revision}


def detail_page(request, context, application, *, form=None, secret=None, notice='', status=200):
    grant = WorkspaceGrant.objects.get(application=application, workspace=context.site)
    form = form if form is not None else GrantForm(workspace=context.site, kind=application.kind,
                                                   initial=form_initial(grant))
    try:
        resource = resource_uri()
    except ValueError:
        resource = ''
    response = render(request, context, 'detail.html', application=application, grant=grant, form=form,
        client_secret=secret, notice=notice, can_manage_client=(application.user_id == context.actor.pk
        or context.actor.is_superuser), resource=resource, service_origin=resource.removesuffix('/api/v1/'))
    response.status_code = status
    return response


@local_admin
def index(request, *, context):
    rows = []
    for application in applications(context).prefetch_related('workspace_grants'):
        grant = next(g for g in application.workspace_grants.all() if g.workspace_id == context.site.pk)
        rows.append({'application': application, 'grant': grant})
    return render(request, context, 'index.html', rows=rows)


@local_admin
def create(request, *, context):
    try:
        resource_uri()
    except ValueError:
        response = render(request, context, 'unconfigured.html')
        response.status_code = 503
        return response
    kind = request.POST.get('kind', '') if request.method == 'POST' else request.GET.get('kind', 'delegated')
    if kind not in ('delegated', 'machine'):
        kind = 'delegated'
    proof = signing.dumps({'key': str(uuid.uuid4()), 'user': context.actor.pk,
                           'workspace': context.site.pk, 'kind': kind}, salt=SALT)
    form = RegistrationForm(request.POST if request.method == 'POST' else None, workspace=context.site,
        kind=kind, initial={'registration': proof, 'kind': kind, 'enabled': True,
        'scopes': ['workspaces.read', 'panels.read'] if kind == 'machine' else ['openid', 'workspaces.read', 'conversations.read']})
    status = 200
    if request.method == 'POST':
        status = 400
        if form.is_valid():
            values = form.cleaned_data
            try:
                token = signing.loads(values['registration'], salt=SALT, max_age=1800)
                if (token.get('user') != context.actor.pk or token.get('workspace') != context.site.pk
                        or token.get('kind') != values['kind']):
                    raise signing.BadSignature()
                result = register_client(context, key=uuid.UUID(token['key']), name=values['name'], kind=values['kind'],
                    redirect_uris=values['redirect_uris'], **{k: v for k, v in form.grant_values().items() if k != 'enabled'})
                return detail_page(request, context, result['application'], secret=result['client_secret'],
                                   notice='客户端已创建。请保存本次密钥，然后在目标系统配置连接。')
            except (signing.BadSignature, ValueError, KeyError):
                form.add_error(None, '创建页面已过期或不属于当前账号。请重新打开创建页面。')
            except ValidationError as error:
                form.add_error(None, '服务身份签名尚未配置。请先完成部署维护中的身份配置，再创建 OpenID 人员授权。'
                    if getattr(error, 'code', '') == 'identity_unavailable' else '名称、回调或授权范围无效，请核对后重试。')
            except CommandConflict:
                form.add_error(None, '客户端已经创建，密钥不会再次显示。请返回列表核对，必要时更换密钥。')
                status = 409
    response = render(request, context, 'create.html', form=form, kind=kind)
    response.status_code = status
    return response


@local_admin
def detail(request, *, context, key):
    application = get_object_or_404(applications(context), key=key)
    if request.method != 'POST':
        return detail_page(request, context, application)
    grant = WorkspaceGrant.objects.get(application=application, workspace=context.site)
    action = request.POST.get('action')
    if action == 'grant':
        form = GrantForm(request.POST, workspace=context.site, kind=application.kind)
    else:
        if application.user_id != context.actor.pk and not context.actor.is_superuser:
            raise PermissionDenied('只有客户端创建者可维护客户端状态和密钥。')
        form = ClientActionForm(request.POST)
    if not form.is_valid():
        return detail_page(request, context, application, form=form if action == 'grant' else None,
                           notice='请核对输入及确认选项后再提交。', status=400)
    if (action == 'grant' and form.cleaned_data['enabled'] and 'openid' in form.cleaned_data['scopes']
            and (not settings.OAUTH2_PROVIDER.get('OIDC_ENABLED') or application.algorithm != 'RS256')):
        form.add_error(None, '此客户端的服务身份签名尚未就绪。请核对服务身份配置和客户端签名算法。')
        return detail_page(request, context, application, form=form, status=400)
    try:
        if action == 'grant':
            set_grant(context, application_id=application.pk, expected_revision=form.cleaned_data['expected_revision'],
                      **form.grant_values())
        else:
            action = form.cleaned_data['action']
            result = update_client(context, application_id=application.pk,
                expected_revision=form.cleaned_data['expected_revision'], rotate_secret=action == 'rotate',
                enabled=True if action == 'enable' else False if action == 'disable' else None)
            if action == 'rotate':
                return detail_page(request, context, result['application'], secret=result['client_secret'],
                    notice='密钥已更换，旧令牌立即失效。请在所有使用此客户端的系统更新密钥并重新授权。')
    except CommandConflict:
        return detail_page(request, context, application, form=form if action == 'grant' else None,
            notice='记录已被更新，本次未保存。请重新打开当前页面，核对最新范围后再操作。', status=409)
    except ValidationError:
        return detail_page(request, context, application, form=form if action == 'grant' else None,
                           notice='授权内容无效，本次未保存。', status=400)
    return redirect(reverse('conversations:api_client', kwargs={'site_id': context.site.pk, 'key': application.key}))
