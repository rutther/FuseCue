"""Host-shell pages backed only by the public service API and local BFF metadata."""
import uuid
from urllib.parse import urlencode
from django.conf import settings
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from pluginhost.models import ServiceConnection, ServiceDelegation
from pluginhost.sdk_access import require_access
from pluginhost.service_connections import flows
from pluginhost.service_connections.transport import Endpoint
from .client import ConversationClient, RemoteError
from .forms import ConnectionForm
from . import presentation

ID = 'siteos.conversations.connector'
SALT = 'siteos.conversation.connector.create.v1'


def url(context, name, **kwargs):
    return reverse('plugin_admin:' + ID + ':' + name, kwargs={'site_id': context.site.pk, **kwargs})


def render(request, context, route, template, *, status=200, **values):
    from pluginhost.rendering import render_page
    response = render_page(request, context=context, route_name=route, title='会话',
        template='siteos_conversation_connector/' + template + '.html',
        values={'context': context, 'site': context.site, 'connections_url': url(context, 'connections'), **values},
        styles=('assets/workspace.css', 'assets/connector.css'), scripts=('assets/workspace.js',))
    response.status_code = status
    response['Referrer-Policy'] = 'same-origin'
    return response


def rows(context):
    return ServiceConnection.objects.filter(site_id=context.site.pk, installation_id=context.plugin_id).defer(
        'client_secret_cipher').order_by('label', 'pk')


def record(context, connection_id):
    value = rows(context).filter(pk=connection_id).first()
    if value is None:
        raise Http404
    return value


def service_workspace_links(connection):
    """Navigation only: independent service still enforces its own login/roles."""
    if not connection.enabled or not connection.remote_workspace_id or not connection.remote_instance_key:
        return {}
    try:
        origin = Endpoint(connection.origin).origin
        if not origin.startswith('https://'):
            return {}
        base = origin + '/app/workspaces/' + str(int(connection.remote_workspace_id)) + '/'
    except (ValueError, TypeError):
        return {}
    return {'service_workspace_url': base + 'inbox/', 'service_accounts_url': base + 'accounts/'}


def selected_connection(request, context, explicit=None):
    key = f'conversation-connection:{context.site.pk}:{context.plugin_id}'
    value = explicit or request.GET.get('connection') or request.session.get(key)
    if not value:
        return None
    try:
        value = uuid.UUID(str(value))
    except ValueError:
        raise Http404 from None
    connection = record(context, value)
    request.session[key] = str(connection.pk)
    return connection


def picker(request, context, *, route='inbox'):
    return render(request, context, route, 'picker', choices=[{'label': row.label,
        'url': url(context, route) + '?' + urlencode({'connection': row.pk}), 'enabled': row.enabled} for row in rows(context)])


def connections(request, *, context):
    entries = []
    for connection in rows(context):
        delegation = ServiceDelegation.objects.filter(connection=connection, user=context.actor).first()
        entries.append({'connection': connection, 'delegation': delegation,
                        'url': url(context, 'connection', connection_id=connection.pk)})
    return render(request, context, 'connections', 'connections', entries=entries,
        can_manage='connections.manage' in context.permissions, create_url=url(context, 'create'))


def callback_uri(context, key):
    origin = getattr(settings, 'SITEOS_SERVICE_CALLBACK_ORIGIN', '') or context.site.base_url
    origin = Endpoint(origin).origin
    if not origin.startswith('https://'):
        raise ValueError('回调地址需要已配置的 HTTPS 后台入口。')
    return origin + url(context, 'callback', connection_id=key)


def create(request, *, context):
    # Recheck authority without replacing the request-bound SDK context. The
    # host shell requires the very context attached by the route guard.
    require_access(context.actor, context.plugin_id, context.site.pk, 'connections.manage')
    key = uuid.uuid4()
    if request.method == 'POST':
        try:
            saved = signing.loads(request.POST.get('registration', ''), salt=SALT, max_age=1800)
            if saved.get('user') != context.actor.pk or saved.get('site') != context.site.pk or saved.get('plugin') != context.plugin_id:
                raise ValueError()
            key = uuid.UUID(saved['key'])
        except (ValueError, KeyError, signing.BadSignature):
            return render(request, context, 'connections', 'failure', status=400,
                          error='创建页面已过期或不属于当前账号。请重新打开创建页面。')
    proof = signing.dumps({'user': context.actor.pk, 'site': context.site.pk,
                          'plugin': context.plugin_id, 'key': str(key)}, salt=SALT)
    form = ConnectionForm(request.POST if request.method == 'POST' else None,
                          initial={'registration': proof, 'scopes': ['conversations.read']})
    try:
        callback = callback_uri(context, key)
    except ValueError:
        return render(request, context, 'connections', 'failure', status=503,
                      error='当前站点尚未配置可用的 HTTPS 后台回调入口，请先完成部署入口配置。')
    status = 200
    if request.method == 'POST':
        status = 400
        if form.is_valid():
            values = form.cleaned_data
            try:
                connection = flows.create_connection(context, key=key, label=values['label'], origin=values['origin'],
                    callback_uri=callback, client_id=values['client_id'], client_secret=values['client_secret'],
                    scopes=['openid', 'workspaces.read', *values['scopes']])
                return redirect(url(context, 'connection', connection_id=connection.pk))
            except ValueError:
                form.add_error(None, '连接未创建。请核对服务根地址、独立部署密钥和客户端配置；重复创建请返回列表核对。')
    return render(request, context, 'connections', 'create', status=status, form=form, callback_uri=callback)


def connection(request, *, context, connection_id):
    connection = record(context, connection_id)
    message, remote_workspaces, status = '', None, 200
    if request.method == 'POST':
        action = request.POST.get('action')
        try:
            if action == 'authorize':
                result = flows.begin_authorization(context, connection_id=connection.pk,
                                                   session_key=request.session.session_key)
                response = redirect(result['authorization_url'])
                response['Referrer-Policy'] = 'no-referrer'
                return response
            elif action == 'disconnect':
                if request.POST.get('confirm') != 'yes':
                    raise ValueError()
                flows.disconnect_person(context, connection_id=connection.pk)
                message = '网站已断开个人授权，需要的远端撤销已登记。独立会话服务继续运行。'
            elif action == 'workspaces':
                require_access(context.actor, context.plugin_id, context.site.pk, 'connections.manage')
                remote_workspaces = ConversationClient(context, connection.pk).workspaces()['results']
            elif action == 'map':
                if request.POST.get('confirm') != 'yes':
                    raise ValueError()
                remote_id, remote_key = request.POST.get('workspace', '').split(':', 1)
                connection = flows.bind_workspace(context, connection_id=connection.pk, workspace_id=int(remote_id),
                    workspace_key=uuid.UUID(remote_key), expected_revision=int(request.POST.get('expected_revision', '')))
                message = '工作区已保存。连接范围改变后，人员需要重新授权。'
            elif action in ('enable', 'disable'):
                if request.POST.get('confirm') != 'yes':
                    raise ValueError()
                connection = flows.set_connection_enabled(context, connection_id=connection.pk, enabled=action == 'enable',
                    expected_revision=int(request.POST.get('expected_revision', '')))
                message = '网站连接状态已保存。此操作不停止独立会话服务或渠道。'
            else:
                raise ValueError()
        except (ValueError, RemoteError) as error:
            status = getattr(error, 'status', 409 if isinstance(error, flows.ConnectionConflict) else 400)
            message = str(error) if isinstance(error, (RemoteError, flows.ConnectionConflict)) else '操作未完成，请核对输入及确认选项。'
    delegation = ServiceDelegation.objects.filter(connection=connection, user=context.actor).first()
    return render(request, context, 'connections', 'connection', status=status, connection=connection,
        delegation=delegation, message=message, remote_workspaces=remote_workspaces,
        can_manage='connections.manage' in context.permissions,
        **service_workspace_links(connection),
        inbox_url=url(context, 'inbox') + '?' + urlencode({'connection': connection.pk}))


def callback(request, *, context, connection_id):
    connection = record(context, connection_id)
    try:
        # No user IDs or token fields are accepted from the browser. The fixed
        # callback is used rather than allowing an arbitrary Host-derived URI.
        flows.finish_authorization(context, state=request.GET.get('state', ''),
            session_key=request.session.session_key, response_url=connection.callback_uri + '?' + request.GET.urlencode())
        response = redirect(url(context, 'connection', connection_id=connection.pk))
        response['Referrer-Policy'] = 'no-referrer'
        return response
    except ValueError:
        response = render(request, context, 'connections', 'failure', status=409,
                      error='本次授权未接入。请返回连接管理核对人员、服务身份和工作区后重新授权。')
        response['Referrer-Policy'] = 'no-referrer'
        return response


def queue_url(request, context, connection, **changes):
    values = {key: value for key, value in request.GET.items() if key in ('q', 'scope', 'page', 'thread', 'messages_page', 'messages_cursor')}
    for key, value in changes.items():
        if value is None:
            values.pop(key, None)
        else:
            values[key] = str(value)
    values['connection'] = str(connection.pk)
    return url(context, 'inbox') + '?' + urlencode(values)


def inbox(request, *, context, connection_override=None, command_error=None):
    connection = selected_connection(request, context, connection_override)
    if connection is None:
        return picker(request, context)
    error, uncertain = command_error or (None, False)
    try:
        query, scope = request.GET.get('q', '').strip(), request.GET.get('scope', 'open')
        client = ConversationClient(context, connection.pk)
        data = client.threads(query=query, scope=scope, page=int(request.GET.get('page', '1')))
        page = presentation.page(data['pagination'])
        threads = [presentation.thread(value) for value in data['results']]
        selected = None
        selected_id = request.GET.get('thread') or (threads[0].pk if threads else None)
        if selected_id is not None:
            selected = presentation.thread(client.detail(int(selected_id)), detail=True)
        message_page, timeline = None, []
        if selected:
            if 'messages_cursor' in request.GET:
                messages = client.messages(selected.pk, cursor=request.GET['messages_cursor'])
            else:
                messages = client.messages(selected.pk, page=int(request.GET.get('messages_page', '1')))
            message_page = presentation.page(messages['pagination'])
            timeline = [presentation.message(value) for value in reversed(messages['results'])]
        writable = selected is not None and selected.privacy_state == 'active'
        submitted_note = bool(error and request.POST.get('action') == 'note')
        submitted_reply = bool(error and request.POST.get('action') == 'reply')
        values = dict(query=query, scope=scope, page=page, selected=selected, timeline=timeline,
            entries=[{'thread': value, 'url': queue_url(request, context, connection, thread=value.pk, messages_page=1, messages_cursor=None)} for value in threads],
            latest_url=queue_url(request, context, connection, thread=selected.pk, messages_page=1, messages_cursor=None) if selected else '',
            command_url=url(context, 'command', connection_id=connection.pk, conversation_id=selected.pk)
                + ('?' + request.GET.urlencode() if request.GET else '') if selected else '',
            note_key=request.POST.get('idempotency_key') if submitted_note else uuid.uuid4().hex,
            note_revision=request.POST.get('expected_revision') if submitted_note and uncertain else None,
            reply_key=request.POST.get('idempotency_key') if submitted_reply and uncertain else uuid.uuid4().hex,
            reply_revision=request.POST.get('expected_revision') if submitted_reply and uncertain else None,
            reply_draft=request.POST.get('body', '')[:4096] if submitted_reply else '',
            composer_mode='reply' if submitted_reply else 'note' if submitted_note else '',
            claim_key=uuid.uuid4().hex, read_key=uuid.uuid4().hex, state_key=uuid.uuid4().hex,
            note_draft=request.POST.get('body', '')[:20000] if submitted_note else '', error=error, command_uncertain=uncertain,
            can_reply=writable and 'conversations.reply' in context.permissions and 'note' in selected.actions,
            can_send=writable and 'conversations.reply' in context.permissions and 'reply' in selected.actions,
            can_assign=writable and 'conversations.assign' in context.permissions and 'claim' in selected.actions,
            can_mark_read=writable and 'conversations.reply' in context.permissions and 'read' in selected.actions,
            previous_url=queue_url(request, context, connection, page=page.previous) if page.previous else '',
            next_url=queue_url(request, context, connection, page=page.next) if page.next else '',
            older_url=queue_url(request, context, connection, thread=selected.pk,
                messages_page=None if message_page.cursor_capable else message_page.next,
                messages_cursor=message_page.next_cursor) if message_page and message_page.next else '',
            newer_url=queue_url(request, context, connection, thread=selected.pk,
                messages_page=None if message_page.cursor_capable else message_page.previous,
                messages_cursor=message_page.previous_cursor) if message_page and message_page.previous else '')
        return render(request, context, 'inbox', 'inbox', status=503 if uncertain else 409 if error else 200,
                      connection=connection, **service_workspace_links(connection), **values)
    except (ValueError, RemoteError) as problem:
        return render(request, context, 'inbox', 'failure', status=getattr(problem, 'status', 503),
            error=error or '服务暂不可读取，请核对连接与个人授权；可返回第一页重新加载。',
            retry_url=queue_url(request, context, connection, page=1, messages_page=1, messages_cursor=None), command_uncertain=uncertain,
            draft=request.POST.get('body', '')[:20000] if request.POST.get('action') in ('note', 'reply') else '',
            original_action='reply' if request.POST.get('action') == 'reply' else 'note',
            retry_command=url(context, 'command', connection_id=connection.pk, conversation_id=int(request.GET['thread']))
                if request.POST and request.GET.get('thread', '').isdigit() else '',
            original_revision=request.POST.get('expected_revision', ''), original_key=request.POST.get('idempotency_key', ''))


def command(request, *, context, connection_id, conversation_id):
    request.GET = request.GET.copy()
    request.GET.update({'thread': str(conversation_id), 'connection': str(connection_id)})
    try:
        ConversationClient(context, connection_id).command(conversation_id,
            action=request.POST.get('action'), revision=int(request.POST.get('expected_revision', '')),
            key=request.POST.get('idempotency_key', ''), body=request.POST.get('body', ''))
        return redirect(queue_url(request, context, record(context, connection_id), thread=conversation_id))
    except (ValueError, RemoteError) as error:
        detail = str(error) if isinstance(error, (RemoteError, flows.ConnectionConflict)) else '操作内容或版本无效，请核对。'
        return inbox(request, context=context, connection_override=connection_id,
                     command_error=(detail, getattr(error, 'uncertain', False)))


def panel(request, *, context):
    connection = selected_connection(request, context)
    if connection is None:
        return picker(request, context, route='panel')
    try:
        result = ConversationClient(context, connection.pk).panel()
        return render(request, context, 'panel', 'panel', connection=connection, result=result,
                      sampled_at=presentation.moment(result['sampled_at']))
    except ValueError:
        return render(request, context, 'panel', 'failure', status=503,
                      error='面板暂不可读取。当前未显示旧值或假 0，请核对连接后重试。')
