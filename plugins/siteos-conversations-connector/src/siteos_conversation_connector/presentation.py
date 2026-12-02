"""DTO-only adaptation for the shared conversation content template."""
from types import SimpleNamespace as DTO
from django.utils.dateparse import parse_datetime
from .client import integer, RemoteError


def moment(value):
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 50:
        raise RemoteError('服务返回的时间格式无法核对。')
    try:
        result = parse_datetime(value)
        if result is None:
            raise ValueError()
        return result
    except ValueError:
        raise RemoteError('服务返回的时间格式无法核对。') from None


def person(value):
    if value is None:
        return None
    return DTO(pk=integer(value['id']), get_username=value['name'])


def thread(value, *, detail=False):
    try:
        account = value['account']
        actions = value.get('actions', [])
        if detail and ('actions' not in value or not isinstance(actions, list) or not all(isinstance(item, str) for item in actions)):
            raise RemoteError('会话服务需升级以提供当前操作权限；此处不会猜测写入权限。')
        if value['status'] not in ('open', 'closed') or value['privacy_state'] not in ('active', 'restricted', 'erased'):
            raise ValueError()
        return DTO(pk=integer(value['id']), revision=integer(value['revision'], minimum=0),
            display_name=value['display_name'], external_contact_id=value['external_contact_id'],
            status=value['status'], privacy_state=value['privacy_state'], actions=frozenset(actions),
            unread_count=integer(value['unread_count'], minimum=0),
            reply_due=value['reply_due'], last_message_at=moment(value['last_message_at']),
            last_message_preview=value['last_message_preview'], owner=person(value['owner']),
            account=DTO(pk=integer(account['id']), name=account['name'], channel=account['channel'],
                display_identity=account['display_identity'], inbox=DTO(pk=integer(account['inbox_id']), name=account['inbox_name'])))
    except (KeyError, TypeError, ValueError):
        raise RemoteError('服务返回的会话信息无法核对。') from None


def message(value):
    return DTO(pk=integer(value['id']), direction=value['direction'], body=value['body'],
               state=value.get('state', 'unknown'),
               occurred_at=moment(value['occurred_at']), author=person(value['author']))


def page(value):
    try:
        cursor_capable = 'next_cursor' in value or 'previous_cursor' in value
        cursors = {}
        if cursor_capable:
            for name in ('next_cursor', 'previous_cursor'):
                token = value[name]
                if token is not None and (not isinstance(token, str) or not 1 <= len(token) <= 4096):
                    raise ValueError()
                cursors[name] = token
        else:
            cursors = {'next_cursor': None, 'previous_cursor': None}
        return DTO(number=integer(value['page']), start_index=integer(value['start'], minimum=0),
            end_index=integer(value['end'], minimum=0), paginator=DTO(count=integer(value['total'], minimum=0),
            num_pages=integer(value['pages'])), previous=value['previous'], next=value['next'],
            cursor_capable=cursor_capable, **cursors)
    except (KeyError, TypeError, ValueError):
        raise RemoteError('服务返回的分页信息无法核对。') from None
