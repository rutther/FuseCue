"""Read-only graph projection for the collection the operator is viewing."""
from django.urls import reverse

from leads.measurement_routing import legacy_integrations
from leads.models import LeadFormDefinition
from marketing.flow_runtime import effective_revisions, runtime_environment
from marketing.models import MarketingRuntimeBinding, MarketingRuntimeRevision
from marketing.pixel_catalog import pixel_catalog


def collection_relations(site, loops):
    catalog = pixel_catalog(site)
    forms = list(LeadFormDefinition.objects.filter(site=site, channel='website')
                 .values('id', 'code', 'name', 'capi_enabled'))
    for form in forms:
        form['url'] = reverse('console:marketing_form_edit', args=[form['id']])

    bindings = list(MarketingRuntimeBinding.objects.filter(loop__in=loops)
                    .select_related('loop', 'integration__provider'))
    revisions = {r.revision_key: r for r in MarketingRuntimeRevision.objects.filter(
        site=site, revision_key__in=[b.active_revision_key for b in bindings]
    ).select_related('integration__provider')}
    scopes = {}
    effective = set(effective_revisions(site).values_list('revision_key', flat=True))
    for binding in bindings:
        revision = revisions.get(binding.active_revision_key)
        if binding.active_revision_key and (not revision or revision.binding_id != binding.pk):
            continue
        scope = revision.config_json if revision else binding.draft_json
        target = revision.integration if revision else binding.integration
        route = dict(landing=scope.get('landingPaths', []), lead=scope.get('leadPaths', []),
                     form=str(scope.get('formId', '')), target=None, name=binding.loop.name,
                     version=binding.version, flowVersion=binding.loop.desired_revision,
                     revision=str(binding.active_revision_key or ''),
                     effective=bool(revision and revision.revision_key in effective and
                                    target and revision.pixel_id == target.public_id))
        if target and target.site_id == site.pk:
            route['target'] = dict(id=target.pk, name=target.name, platform=target.provider.code,
                                   pixel=revision.pixel_id if revision else target.public_id,
                                   url=reverse('console:marketing_integration_edit', args=[target.pk]))
        scopes[str(binding.loop.loop_key)] = route

    return {'site': site.pk, 'forms': forms, 'scopes': scopes,
            'pages': catalog['pages'], 'catalogAvailable': catalog['available'],
            'environment': runtime_environment(),
            'siteTargets': [{'pixel': t.public_id, 'name': t.name,
                             'url': reverse('console:marketing_integration_edit', args=[t.pk])}
                            for t in legacy_integrations(site)]}
