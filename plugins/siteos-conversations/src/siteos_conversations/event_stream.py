"""Publish committed events in a workspace-serialized stream, not source PK order."""
from django.db import transaction
from .admission import admitted
from .models import Event, EventPublication


@admitted('write')
@transaction.atomic
def publish_committed(site_id, *, batch_size=1000):
    workspace = Event._meta.get_field('site').remote_field.model
    # NO KEY UPDATE serializes publishers without blocking FK inserts by an
    # uncommitted source writer. FOR UPDATE would wait on the very late commit
    # that the stream must allow to arrive on a subsequent poll.
    workspace.objects.select_for_update(no_key=True).get(pk=site_id)
    # Source writers need not wait for publication. A late commit becomes visible
    # on a later poll and receives a NEW publication cursor regardless of source ID.
    pending = Event.objects.filter(site_id=site_id, publication__isnull=True).order_by('pk')
    ids = list(pending.values_list('pk', flat=True)[:batch_size + 1])
    EventPublication.objects.bulk_create([EventPublication(event_id=pk) for pk in ids[:batch_size]])
    return len(ids) > batch_size
