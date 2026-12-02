"""Server-rendered PC workspace using the host's authenticated plugin routes."""
import uuid
from django.conf import settings

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import OperationalError
from django.db.models import Q
from django.http import Http404
from django.shortcuts import redirect
from django.urls import reverse

from . import api, configuration, outbound, history
from .forms import InboxCreateForm, MemberForm
from .models import ChannelAccount, Conversation, Event, Inbox, InboxMember


def _url(context, name, **kwargs):
    namespace = getattr(settings, 'CONVERSATIONS_ROUTE_NAMESPACE', 'plugin_admin:siteos.conversations')
    return reverse(namespace + ':' + name, kwargs={'site_id': context.site.pk, **kwargs})


def _query_url(request, context, **changes):
    query = request.GET.copy()
    for key, value in changes.items():
        if value is None:
            query.pop(key, None)
        else:
            query[key] = str(value)
    return _url(context, 'inbox') + ('?' + query.urlencode() if query else '')


def _render(request, context, route, title, *, template=None, **values):
    from django.utils.module_loading import import_string
    render_page = import_string(getattr(settings, 'CONVERSATIONS_PAGE_RENDERER', 'pluginhost.rendering.render_page'))
    response = render_page(request, context=context, route_name=route, title=title,
                template=template or 'siteos_conversations/' + route + '.html',
                values={'site': context.site, 'context': context, **values},
                styles=('assets/workspace.css',), scripts=('assets/workspace.js',))
    return response


def inbox(request, *, context, error='', status=200):
    query = request.GET.get('q', '').strip()[:200]
    scope = request.GET.get('scope', 'open')
    if scope not in ('open', 'closed', 'all'):
        scope = 'open'
    rows = api.visible_conversations(context).select_related('account__inbox', 'owner').order_by('-last_message_at', '-id')
    if scope != 'all':
        rows = rows.filter(status=scope)
    if query:
        rows = rows.filter(Q(display_name__icontains=query) | Q(external_contact_id__icontains=query) |
                           Q(last_message_preview__icontains=query))
    page = Paginator(rows, 25).get_page(request.GET.get('page'))
    selected = None
    if request.GET.get('thread'):
        try:
            selected = api.visible_conversations(context).select_related('account__inbox', 'owner').get(pk=int(request.GET['thread']))
        except (ValueError, TypeError, Conversation.DoesNotExist):
            raise Http404('会话不存在或不在当前收件范围。')
    elif page.object_list:
        selected = page.object_list[0]
    entries = [{'thread': item, 'url': _query_url(request, context, thread=item.pk, messages_page=1, messages_cursor=None)} for item in page.object_list]
    message_page = None
    latest_url = _query_url(request, context, thread=selected.pk, messages_page=1, messages_cursor=None) if selected else ''
    if selected:
        try:
            message_page = history.read(selected, site_id=context.site.pk,
                cursor=request.GET.get('messages_cursor'), number=request.GET.get('messages_page'))
        except history.HistoryError as problem:
            error = ' '.join(problem.messages)
            status = 400
    timeline = list(reversed(message_page.object_list)) if message_page else []
    if getattr(settings, 'CONVERSATIONS_ATTACHMENT_PAGES', False):
        for message in timeline:
            message.visible_attachments = [{'name': item.filename, 'url': _url(context, 'attachment', attachment_id=item.pk)}
                for item in message.attachments.all() if item.retired_at is None and item.status not in ('retired', 'deleted', 'cleanup_pending')]
    actor = api._actor(context, 'conversations.read')
    writable = bool(selected and selected.privacy_state == 'active' and
                   (actor.is_superuser or 'conversations.admin' in context.permissions or
                    InboxMember.objects.filter(inbox_id=selected.account.inbox_id, user=actor,
                                               enabled=True, role__in=('agent', 'manager')).exists()))
    response = _render(request, context, 'inbox', '会话', query=query, scope=scope, page=page, entries=entries,
        selected=selected, timeline=timeline, error=error, latest_url=latest_url,
        command_url=(_url(context, 'command', conversation_id=selected.pk) +
                     ('?' + request.GET.urlencode() if request.GET else '')) if selected else '',
        note_key=uuid.uuid4().hex, claim_key=uuid.uuid4().hex, read_key=uuid.uuid4().hex, state_key=uuid.uuid4().hex,
        reply_key=uuid.uuid4().hex,
        template_url=(_url(context, 'template_compose', conversation_id=selected.pk) if selected and writable
            and 'conversations.reply' in context.permissions and selected.account.channel == 'whatsapp'
            and getattr(settings, 'CONVERSATIONS_TEMPLATE_COMPOSER', False) else ''),
        can_send='conversations.reply' in context.permissions and writable and outbound.can_reply(selected),
        reply_draft=request.POST.get('body', '')[:4096] if error and request.POST.get('action') == 'reply' else '',
        composer_mode='reply' if request.POST.get('action') == 'reply' else 'note' if request.POST.get('action') == 'note' else '',
        can_reply='conversations.reply' in context.permissions and writable,
        can_assign='conversations.assign' in context.permissions and writable,
        can_mark_read=writable and 'conversations.reply' in context.permissions,
        note_draft=request.POST.get('body', '')[:20000] if error and request.POST.get('action') == 'note' else '',
        previous_url=_query_url(request, context, page=page.previous_page_number()) if page.has_previous() else '',
        next_url=_query_url(request, context, page=page.next_page_number()) if page.has_next() else '',
        older_url=_query_url(request, context, thread=selected.pk, messages_page=None, messages_cursor=message_page.next_cursor) if message_page and message_page.next_cursor else '',
        newer_url=_query_url(request, context, thread=selected.pk, messages_page=None, messages_cursor=message_page.previous_cursor) if message_page and message_page.previous_cursor else '')
    response.status_code = status
    return response


def command(request, *, context, conversation_id):
    if request.method != 'POST':
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(['POST'])
    try:
        revision = int(request.POST.get('expected_revision', ''))
        arguments = {'expected_revision': revision, 'idempotency_key': request.POST.get('idempotency_key', '')}
        action = request.POST.get('action')
        if action == 'note':
            api.add_note(context, conversation_id, body=request.POST.get('body', ''), **arguments)
        elif action == 'reply':
            outbound.queue_text(context, conversation_id, body=request.POST.get('body', ''), **arguments)
        elif action == 'claim':
            api.claim(context, conversation_id, **arguments)
        elif action == 'read':
            api.mark_read(context, conversation_id, **arguments)
        elif action in ('open', 'closed'):
            api.set_status(context, conversation_id, status=action, **arguments)
        else:
            raise ValidationError('操作无效。')
    except OperationalError:
        # A broken connection is not proof of rollback. In particular, the
        # server may have committed before the acknowledgement was lost.
        # Render without querying the unavailable queue; replay retains the
        # exact command fingerprint and still passes the domain's live guards.
        response = _render(request, context, 'inbox', '操作结果待核对',
            template='siteos_conversations/command_unconfirmed.html',
            retry_url=request.get_full_path(), inbox_url=_url(context, 'inbox'),
            command_action=request.POST.get('action', ''),
            command_revision=request.POST.get('expected_revision', ''),
            command_key=request.POST.get('idempotency_key', ''),
            command_body=request.POST.get('body', '')[:20000])
        response.status_code = 503
        return response
    except (ValueError, ValidationError, api.CommandConflict) as error:
        request.GET = request.GET.copy()
        request.GET['thread'] = str(conversation_id)
        text = error.messages[0] if isinstance(error, ValidationError) else str(error) if isinstance(error, api.CommandConflict) else '会话版本无效，请刷新后重试。'
        return inbox(request, context=context, error=text, status=409 if isinstance(error, api.CommandConflict) else 400)
    return redirect(_query_url(request, context, thread=conversation_id))


def _managed_inboxes(context):
    actor = api._actor(context, 'conversations.manage')
    rows = Inbox.objects.filter(site=context.site, enabled=True)
    allowed = context.allowed_inbox_ids() if callable(getattr(context, 'allowed_inbox_ids', None)) else None
    if allowed is not None:
        rows = rows.filter(pk__in=allowed)
    if actor.is_superuser or 'conversations.admin' in context.permissions:
        return rows
    return rows.filter(members__user=actor, members__enabled=True, members__role='manager')


def accounts(request, *, context):
    rows = ChannelAccount.objects.filter(inbox__in=_managed_inboxes(context)).select_related('inbox', 'active_binding__connection').order_by('inbox_id', 'id')
    return _render(request, context, 'accounts', '渠道账号', accounts=rows)


def teams(request, *, context):
    from django.contrib.auth import get_user_model
    actor = api._actor(context, 'conversations.manage')
    can_create = actor.is_superuser or 'conversations.admin' in context.permissions
    scopes = list(_managed_inboxes(context).order_by('id'))
    create = InboxCreateForm(request.POST if request.method == 'POST' and request.POST.get('action') == 'inbox_create' else None,
                            prefix='create', initial={'idempotency_key': uuid.uuid4().hex})
    response_status = 200
    if request.method == 'POST' and request.POST.get('action') == 'inbox_create':
        if not can_create:
            raise PermissionDenied('需要会话管理员权限。')
        if create.is_valid():
            try:
                configuration.create_inbox(context, **create.cleaned_data)
                return redirect(_url(context, 'teams'))
            except (ValidationError, api.CommandConflict) as error:
                create.add_error(None, error.messages[0] if isinstance(error, ValidationError) else str(error))
                response_status = 409 if isinstance(error, api.CommandConflict) else 400
        else:
            response_status = 400
    editing = request.POST.get('inbox_id') if request.method == 'POST' else None
    if request.method == 'POST' and request.POST.get('action') == 'member_change':
        if str(editing) not in {str(scope.pk) for scope in scopes}:
            raise PermissionDenied('无法管理此收件范围。')
    groups = []
    for scope in scopes:
        members = list(InboxMember.objects.filter(inbox=scope).select_related('user').order_by('user_id'))
        eligible = (context.eligible_users() if callable(getattr(context, 'eligible_users', None))
                    else get_user_model().objects.filter(is_active=True, is_staff=True))
        if not can_create:
            eligible = eligible.filter(pk__in=[member.user_id for member in members])
        data = request.POST if request.method == 'POST' and request.POST.get('action') == 'member_change' and str(scope.pk) == editing else None
        form = MemberForm(data, prefix='inbox-' + str(scope.pk), eligible_users=eligible.order_by('username'),
                          initial={'expected_revision': scope.revision, 'idempotency_key': uuid.uuid4().hex})
        if data is not None:
            if form.is_valid():
                values = form.cleaned_data
                try:
                    configuration.set_member(context, inbox_id=scope.pk, user_id=values['user'].pk,
                            role=values['role'], enabled=values['enabled'] == '1', expected_revision=values['expected_revision'],
                            idempotency_key=values['idempotency_key'])
                    return redirect(_url(context, 'teams'))
                except (ValidationError, api.CommandConflict) as error:
                    form.add_error(None, error.messages[0] if isinstance(error, ValidationError) else str(error))
                    response_status = 409 if isinstance(error, api.CommandConflict) else 400
            else:
                response_status = 400
        groups.append({'inbox': scope, 'members': members, 'form': form})
    configuration_error = ''
    if request.method == 'POST' and request.POST.get('action') not in ('inbox_create', 'member_change'):
        configuration_error = '配置操作无效，请刷新后重试。'
        response_status = 400
    response = _render(request, context, 'teams', '团队规则', groups=groups, create_form=create, can_create=can_create,
                       configuration_error=configuration_error)
    response.status_code = response_status
    return response


def runtime(request, *, context):
    actor = api._actor(context, 'conversations.manage')
    rows = Event.objects.filter(site=context.site).select_related('conversation').order_by('-id')
    if not actor.is_superuser and 'conversations.admin' not in context.permissions:
        allowed = list(_managed_inboxes(context).values_list('pk', flat=True))
        rows = rows.filter(Q(conversation__account__inbox_id__in=allowed) |
                           Q(conversation__isnull=True, payload__inbox_id__in=allowed))
    page = Paginator(rows, 50).get_page(request.GET.get('page'))
    inbox_names = dict(_managed_inboxes(context).values_list('pk', 'name'))
    labels = {'message.received':'收到消息', 'message.imported':'导入历史消息',
              'conversation.note_added':'已保存内部备注', 'conversation.claimed':'已分配负责人',
              'conversation.read':'已标为已读', 'conversation.status_changed':'会话状态已更新',
              'inbox.created':'已创建收件范围', 'inbox.member_changed':'成员规则已更新',
              'account.created':'已创建账号草稿', 'account.binding_changed':'账号绑定已更新',
              'connection.created':'已创建授权连接', 'whatsapp.account_configured':'已保存 WhatsApp 账号草稿',
              'account.switches_changed':'已更新账号收发开关', 'channel.webhook_needs_review':'平台回调需要核对',
              'message.queued':'回复已进入发送队列', 'message.delivery_changed':'消息发送状态已更新',
              'message.delivery_reconciled':'已按平台证据核对投递',
              'conversation.contact_preference_changed':'联系偏好已更新'}
    for event in page.object_list:
        event.label = labels.get(event.event_type, '其他会话操作')
        payload = event.payload if isinstance(event.payload, dict) else {}
        if event.conversation_id:
            event.subject_label = '会话 #' + str(event.conversation_id)
        elif payload.get('inbox_id') in inbox_names:
            event.subject_label = '收件范围：' + inbox_names[payload['inbox_id']]
        elif type(payload.get('account_id')) is int:
            event.subject_label = '业务账号 #' + str(payload['account_id'])
        elif type(payload.get('connection_id')) is int:
            event.subject_label = '授权连接 #' + str(payload['connection_id'])
        else:
            event.subject_label = '站点配置'
    return _render(request, context, 'runtime', '运行记录', events=page)
