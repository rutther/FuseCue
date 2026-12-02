"""Bounded retries of durable RFC7009 jobs; refresh tokens are never retried here."""
from datetime import timedelta
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from pluginhost.models import ServiceRevocation
from .flows import process_revocation, ConnectionBusy, ConnectionConflict
from .provider import ProviderError


@sensitive_variables()
def drain_revocations(*, limit=20, stopped=lambda: False):
    if transaction.get_connection().in_atomic_block:
        raise ConnectionConflict('撤销队列需要独立的非事务执行范围。')
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('撤销批次应为1至100。')
    cutoff = timezone.now() - timedelta(seconds=60)
    due = (Q(state='queued') & (Q(started_at__isnull=True) | Q(started_at__lte=cutoff))) | Q(
        state='running', started_at__lte=cutoff)
    ids = list(ServiceRevocation.objects.filter(due).order_by('created_at', 'pk').values_list('pk', flat=True)[:limit])
    result = {'completed': 0, 'retained': 0, 'busy': 0}
    for job_id in ids:
        if stopped():
            break
        try:
            # process_revocation commits its lease before IO and fences its
            # final write. Multiple workers may select, but cannot own, one job.
            process_revocation(job_id)
        except ConnectionBusy:
            result['busy'] += 1
        except ProviderError:
            # started_at persists across failure, giving a restart-safe delay.
            result['retained'] += 1
        else:
            result['completed'] += 1
    return result
