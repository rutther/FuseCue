"""Read-only impact of one binding on its original pending event routes."""
from django.utils import timezone


def runtime_queue_impact(*, loop, binding, unchanged, credential_ok):
    from leads.models import LeadEventOutbox, LeadMeasurementRoute
    from leads.measurement_routing import routing_business_permitted
    from leads.meta_event_policy import meta_outbox_time_error
    from .flow_runtime import effective_revisions
    from .models import MarketingRuntimeRevision

    result = {'total':0, 'canContinue':0, 'needsReview':0, 'blocked':0, 'sharedActive':0,
        'computedAt':timezone.now().isoformat(),
        'notice':'按本方案原始路由统计待发事件；发送前仍需复核许可、凭据与平台时窗，不代表已发送。'}
    if not binding or not binding.integration_id:
        return result
    integration = binding.integration
    own_keys = {str(k) for k in MarketingRuntimeRevision.objects.filter(binding=binding).values_list('revision_key',flat=True)}
    if not own_keys:
        return result
    active_key = str(binding.active_revision_key or '')
    effective = list(effective_revisions(loop.site).filter(integration=integration).values_list('revision_key','binding_id'))
    effective_keys = {str(key) for key,_ in effective}
    other_keys = {str(key) for key,owner in effective if owner != binding.pk}
    events = LeadEventOutbox.objects.filter(integration=integration,submission__site=loop.site,
        status__in=('pending','failed')).select_related('submission__site','submission__form')
    routes = {row.submission_id: row for row in LeadMeasurementRoute.objects.filter(
        integration=integration,submission_id__in=events.values('submission_id'),routing_mode='flow_scoped')}
    for event in events.iterator(chunk_size=200):
        route = routes.get(event.submission_id)
        keys = set(route.revision_keys or []) if route else set()
        if not keys.intersection(own_keys):
            continue
        result['total'] += 1
        lead = event.submission
        if (not credential_ok or not routing_business_permitted(lead,integration)
            or meta_outbox_time_error(event, lead)):
            result['blocked'] += 1
        elif (route.pixel_id != integration.public_id or integration.routing_mode != 'flow_scoped'
            or event.stage_key not in route.event_contract):
            result['needsReview'] += 1
        elif keys.intersection(effective_keys) or (binding.paused and unchanged and active_key in keys):
            result['canContinue'] += 1
            if keys.intersection(other_keys):
                result['sharedActive'] += 1
        else:
            result['needsReview'] += 1
    return result
