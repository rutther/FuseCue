"""Local-person REST v1, delegating every write to the shared domain commands."""
from django.core.paginator import Paginator, EmptyPage
from django.db.models import F, Q, Count
from django.http import Http404, JsonResponse
from django.urls import path
from identity.models import Membership, ServiceInstallation
from django.conf import settings
from siteos_conversations import api, configuration, views, outbound, history
from siteos_conversations.models import ChannelAccount, Conversation, Event, Inbox, InboxMember, Message
from django.utils import timezone
from identity.access import context_for
from serviceauth.context import checked_token
from serviceauth.validator import eligible_grants
from . import serializers
from .http_api import endpoint, body, command_key, integer, InvalidRequest, ServiceNotReady


def paginate(request, queryset, serialize, *, default_size=25):
    number = integer(request.GET.get('page', '1'), maximum=1000000)
    size = integer(request.GET.get('page_size', str(default_size)), maximum=100)
    paginator = Paginator(queryset, size)
    try:
        page = paginator.page(number)
    except EmptyPage:
        raise InvalidRequest from None
    return {'results': [serialize(row) for row in page],
            'pagination': {'page': page.number, 'page_size': size, 'pages': paginator.num_pages,
                'total': paginator.count, 'start': page.start_index(), 'end': page.end_index(),
                'next': page.next_page_number() if page.has_next() else None,
                'previous': page.previous_page_number() if page.has_previous() else None}}


def thread(context, conversation_id):
    if not 1 <= conversation_id <= 2**63 - 1:
        raise Http404
    value = api.visible_conversations(context).select_related('account__inbox', 'owner').filter(pk=conversation_id).first()
    if value is None:
        raise Http404
    return value


@endpoint('GET', workspace=False, allow_machine=True, scope='workspaces.read')
def installation_identity(request):
    installation = ServiceInstallation.objects.filter(pk=1).first()
    if (installation is None or installation.instance_id != settings.CONVERSATIONS_INSTANCE_ID
            or installation.release_digest != settings.CONVERSATIONS_RELEASE_DIGEST):
        raise ServiceNotReady()
    return {'instance_key': str(installation.operation_id), 'instance_id': installation.instance_id,
            'api_version': '1', 'release_digest': installation.release_digest}


@endpoint('GET', workspace=False, allow_machine=True)
def workspaces(request):
    oauth = getattr(request, 'service_oauth', None)
    if oauth is not None:
        token = checked_token(oauth.access_token)
        grants = [(grant, scopes) for grant, scopes in eligible_grants(token.application, token.user)
                  if 'workspaces.read' in scopes]
        if token.application.kind == 'machine':
            return {'principal': {'kind': 'machine', 'key': str(token.application.key)},
                    'results': [{'id': grant.workspace_id, 'key': str(grant.workspace.key),
                                 'name': grant.workspace.name, 'role': 'connection'} for grant, _ in grants]}
        granted_ids = [grant.workspace_id for grant, _ in grants]
    else:
        granted_ids = None
    rows = Membership.objects.filter(user=request.user, enabled=True, workspace__enabled=True).select_related('workspace').order_by('workspace_id')
    if granted_ids is not None:
        rows = rows.filter(workspace_id__in=granted_ids)
    return {'results': [{'id': row.workspace_id, 'key': str(row.workspace.key), 'name': row.workspace.name, 'role': row.role} for row in rows]}


@endpoint('GET')
def conversations(request, *, context):
    query = request.GET.get('q', '').strip()
    status = request.GET.get('status', 'open')
    owner = request.GET.get('owner', 'all')
    if len(query) > 200 or status not in ('open', 'closed', 'all') or owner not in ('all', 'mine', 'unassigned'):
        raise InvalidRequest
    rows = api.visible_conversations(context).select_related('account__inbox', 'owner')
    if status != 'all':
        rows = rows.filter(status=status)
    if owner != 'all':
        rows = rows.filter(owner_id=context.actor.pk if owner == 'mine' else None)
    if 'inbox' in request.GET:
        rows = rows.filter(account__inbox_id=integer(request.GET['inbox']))
    if query:
        rows = rows.filter(Q(display_name__icontains=query) | Q(external_contact_id__icontains=query) | Q(last_message_preview__icontains=query))
    return paginate(request, rows.order_by(F('last_message_at').desc(nulls_last=True), '-id'), serializers.conversation)


@endpoint('GET')
def detail(request, *, context, conversation_id):
    selected = thread(context, conversation_id)
    actor = api._actor(context, 'conversations.read')
    writable = selected.privacy_state == 'active' and (actor.is_superuser or 'conversations.admin' in context.permissions
        or InboxMember.objects.filter(inbox_id=selected.account.inbox_id, user=actor, enabled=True,
                                      role__in=('agent', 'manager')).exists())
    actions = []
    if writable and 'conversations.reply' in context.permissions:
        actions += ['note', 'read', 'open', 'closed']
        if outbound.can_reply(selected):
            actions.append('reply')
    if writable and 'conversations.assign' in context.permissions:
        actions.append('claim')
    return {**serializers.conversation(selected), 'actions': actions}


@endpoint('GET')
def messages(request, *, context, conversation_id):
    selected = thread(context, conversation_id)
    try:
        page = history.read(selected, site_id=context.site.pk, cursor=request.GET.get('cursor'),
            number=request.GET.get('page'), size=request.GET.get('page_size'))
    except history.HistoryError:
        return JsonResponse({'error': {'code': 'invalid_history_cursor',
            'detail': '消息历史位置无效或已过期，请重新读取最新消息。'}}, status=400)
    return {'results': [serializers.message(row) for row in page], 'pagination': history.metadata(page)}


@endpoint('POST')
def command(request, *, context, conversation_id, action):
    thread(context, conversation_id)
    fields = {'expected_revision'} | ({'body'} if action == 'notes' else {'status'} if action == 'status' else set())
    payload = body(request, fields)
    key = command_key(request)
    revision = payload.pop('expected_revision')
    commands = {'notes': api.add_note, 'claim': api.claim, 'read': api.mark_read, 'status': api.set_status}
    if action not in commands:
        raise Http404
    result = commands[action](context, conversation_id, expected_revision=revision, idempotency_key=key, **payload)
    value = serializers.conversation(thread(context, conversation_id))
    if isinstance(result, Message):
        value['result_message'] = serializers.message(result)
    return value


@endpoint('POST', scope='conversations.reply')
def send(request, *, context, conversation_id):
    thread(context, conversation_id)
    payload = body(request, {'body', 'expected_revision'})
    result = outbound.queue_text(context, conversation_id,
        idempotency_key=command_key(request), **payload)
    value = serializers.conversation(thread(context, conversation_id))
    value['result_message'] = serializers.message(result)
    return JsonResponse(value, status=202)


@endpoint('GET', 'POST', created=True)
def inboxes(request, *, context):
    if request.method == 'POST':
        payload = body(request, {'name'})
        value = configuration.create_inbox(context, name=payload['name'], idempotency_key=command_key(request))
        # Creation replies remain safely replayable; the boundary supplies 201.
        return serializers.inbox(value)
    api._actor(context, 'conversations.read')
    rows = Inbox.objects.filter(site=context.site, enabled=True)
    allowed = context.allowed_inbox_ids() if callable(getattr(context, 'allowed_inbox_ids', None)) else None
    if allowed is not None:
        rows = rows.filter(pk__in=allowed)
    if 'conversations.admin' not in context.permissions and not context.actor.is_superuser:
        rows = rows.filter(members__user=context.actor, members__enabled=True)
    return {'results': [serializers.inbox(row) for row in rows.order_by('id')]}


@endpoint('GET')
def accounts(request, *, context):
    rows = ChannelAccount.objects.filter(inbox__in=views._managed_inboxes(context)).select_related('inbox').order_by('id')
    return paginate(request, rows, serializers.account)


def projection_inboxes(context, scope):
    if callable(getattr(context, 'authorize_scope', None)):
        context.authorize_scope(scope)
    if getattr(context, 'is_machine', False):
        rows = Inbox.objects.filter(site=context.site, enabled=True)
    else:
        local = context_for(context.actor, context.site.pk)
        rows = views._managed_inboxes(local) if scope == 'events.read' else Inbox.objects.filter(site=context.site, enabled=True)
    allowed = context.allowed_inbox_ids() if callable(getattr(context, 'allowed_inbox_ids', None)) else None
    return rows.filter(pk__in=allowed) if allowed is not None else rows


@endpoint('GET', scope='events.read', allow_machine=True)
def events(request, *, context):
    from siteos_conversations.event_stream import publish_committed
    allowed = projection_inboxes(context, 'events.read')
    # Legacy nonzero source-ID cursors cannot safely map to publication order.
    # Require a reset instead of silently losing late commits at deployment.
    if request.GET.get('after', '0') != '0':
        raise InvalidRequest
    cursor = request.GET.get('cursor', 'p1:0')
    if not cursor.startswith('p1:'):
        raise InvalidRequest
    after = integer(cursor[3:], minimum=0)
    limit = integer(request.GET.get('limit', '100'), maximum=100)
    backlog = publish_committed(context.site.pk)
    rows = Event.objects.filter(site=context.site, publication__pk__gt=after).select_related('publication')
    ids = list(allowed.values_list('pk', flat=True))
    rows = rows.filter(Q(conversation__account__inbox_id__in=ids) | Q(conversation__isnull=True, payload__inbox_id__in=ids))
    values = list(rows.order_by('publication__pk')[:limit + 1])
    safe = ('conversation_id', 'account_id', 'revision', 'actor_id', 'message_id', 'inbox_id', 'member_id', 'record_id')
    return {'results': [{'id': row.pk, 'type': row.event_type, 'conversation_id': row.conversation_id,
             'occurred_at': row.created_at, 'data': {key: value for key, value in row.payload.items()
                if key in safe and type(value) in (int, str, bool, type(None))}} for row in values[:limit]],
            'next_cursor': 'p1:' + str(values[min(limit, len(values)) - 1].publication.pk if values else after),
            'has_more': len(values) > limit or backlog}


@endpoint('GET', scope='panels.read', allow_machine=True)
def panel(request, *, context):
    allowed = projection_inboxes(context, 'panels.read')
    if getattr(context, 'is_machine', False):
        rows = Conversation.objects.filter(account__inbox__in=allowed).exclude(privacy_state='erased')
    else:
        rows = api.visible_conversations(context_for(context.actor, context.site.pk)).filter(account__inbox__in=allowed)
    counts = rows.aggregate(total=Count('id'), open=Count('id', filter=Q(status='open')),
                            closed=Count('id', filter=Q(status='closed')))
    return {'workspace_id': context.site.pk, 'sampled_at': timezone.now(), 'conversations': counts,
            'definition': '当前授权收件范围，排除已清除会话；不表示渠道已接通。'}


urlpatterns = [path('conversations/', conversations), path('conversations/<int:conversation_id>/', detail),
    path('conversations/<int:conversation_id>/send/', send),
    path('conversations/<int:conversation_id>/messages/', messages),
    *[path('conversations/<int:conversation_id>/' + action + '/', command, {'action': action})
      for action in ('notes', 'claim', 'read', 'status')],
    path('inboxes/', inboxes), path('accounts/', accounts), path('events/', events), path('panel/', panel)]
