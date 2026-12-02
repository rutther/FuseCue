"""Bounded message history; a cursor never replaces current thread authorization.

Normal writers serialize creation on the conversation. A first read fixes the
committed ID high-water mark. Later arrivals (including backdated events) belong
to a refreshed history, not to an already-open traversal. No message is copied.
"""
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.paginator import Page, Paginator
from django.db.models import Max, Q
from django.utils.dateparse import parse_datetime
from django.utils.timezone import is_aware

SALT = 'siteos.conversations.message-history.v1'
ORDER = 'occurred_at,id:desc'


class HistoryError(ValidationError):
    def __init__(self):
        super().__init__('消息历史位置无效或已过期，请重新读取最新消息。')


def _integer(value, *, low=1, high=2**63-1):
    if type(value) is not int or not low <= value <= high:
        raise HistoryError()
    return value


def _number(value, default, *, high):
    if value is None:
        return default
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal() or len(value) > 19:
        raise HistoryError()
    return _integer(int(value), high=high)


def read(selected, *, site_id, cursor=None, number=None, size=None):
    """Return descending rows and both stable and legacy navigation contracts.

Callers must resolve ``selected`` through visible_conversations on every request.
Legacy page-number-only callers remain accepted during the client rollout.
"""
    rows = selected.messages.select_related('author').prefetch_related('attachments')
    direction, edge = None, None
    if cursor is not None:
        try:
            if not isinstance(cursor, str) or not 1 <= len(cursor) <= 4096:
                raise HistoryError()
            value = signing.loads(cursor, salt=SALT, max_age=86400)
            if (not isinstance(value, dict) or set(value) != {'v', 'site', 'thread', 'order', 'size', 'cap', 'edge', 'direction', 'page'}
                    or type(value['v']) is not int or value['v'] != 1 or value['order'] != ORDER
                    or _integer(value['site']) != site_id or _integer(value['thread']) != selected.pk
                    or value['direction'] not in ('older', 'newer')):
                raise HistoryError()
            limit = _integer(value['size'], high=100)
            cap = _integer(value['cap'])
            page_number = _integer(value['page'], high=1000000)
            if ((size is not None and _number(size, limit, high=100) != limit)
                    or (number is not None and _number(number, page_number, high=1000000) != page_number)):
                raise HistoryError()
            if not isinstance(value['edge'], list) or len(value['edge']) != 2 or not isinstance(value['edge'][0], str):
                raise HistoryError()
            stamp = parse_datetime(value['edge'][0])
            if stamp is None or not is_aware(stamp):
                raise HistoryError()
            edge = (stamp, _integer(value['edge'][1], high=cap))
            direction = value['direction']
        except (signing.BadSignature, ValueError, TypeError, KeyError, OverflowError):
            raise HistoryError() from None
    else:
        limit = _number(size, 50, high=100)
        page_number = _number(number, 1, high=1000000)
        cap = rows.aggregate(value=Max('id'))['value'] or 0
    anchored = rows.filter(id__lte=cap)
    paginator = Paginator(anchored.order_by('-occurred_at', '-id'), limit)
    if page_number > paginator.num_pages:
        raise HistoryError()
    if direction == 'older':
        candidates = anchored.filter(Q(occurred_at__lt=edge[0]) | Q(occurred_at=edge[0], id__lt=edge[1]))
        items = list(candidates.order_by('-occurred_at', '-id')[:limit])
    elif direction == 'newer':
        candidates = anchored.filter(Q(occurred_at__gt=edge[0]) | Q(occurred_at=edge[0], id__gt=edge[1]))
        items = list(candidates.order_by('occurred_at', 'id')[:limit])
        items.reverse()
    else:
        start = (page_number-1)*limit
        items = list(anchored.order_by('-occurred_at', '-id')[start:start+limit])
    page = Page(items, page_number, paginator)

    def continuation(row, target, next_number):
        return signing.dumps({'v': 1, 'site': site_id, 'thread': selected.pk, 'order': ORDER,
            'size': limit, 'cap': cap, 'edge': [row.occurred_at.isoformat(), row.pk],
            'direction': target, 'page': next_number}, salt=SALT, compress=True)

    page.next_cursor = continuation(items[-1], 'older', page_number+1) if items and page.has_next() else None
    page.previous_cursor = continuation(items[0], 'newer', page_number-1) if items and page.has_previous() else None
    return page


def metadata(page):
    return {'page': page.number, 'page_size': page.paginator.per_page, 'pages': page.paginator.num_pages,
        'total': page.paginator.count, 'start': page.start_index(), 'end': page.end_index(),
        'next': page.next_page_number() if page.has_next() else None,
        'previous': page.previous_page_number() if page.has_previous() else None,
        'next_cursor': page.next_cursor, 'previous_cursor': page.previous_cursor}
