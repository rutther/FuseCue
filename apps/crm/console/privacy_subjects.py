"""Personal attribution is narrower than ordinary company navigation."""
import hashlib
import json

from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone

from leads.crm_relationships import all_linked_targets_in_scope_q
from leads.models import Activity, CrmAttachment, Task


def personal_record_scope(**relationships):
    return all_linked_targets_in_scope_q(**relationships) & (
        Q(submission_id__in=relationships['submission_ids'])
        | Q(contact_id__in=relationships['contact_ids'])
        | Q(opportunity_id__in=relationships['opportunity_ids'])
    )


def company_shared_review(*, item, relationships):
    """Count only company-only records; disclose no unrelated record contents.

    The version identifies the current review snapshot, including mutable
    task content. New or changed shared records invalidate an old assertion.
    It is a concurrency check, never a permission or ownership grant.
    """
    scope = all_linked_targets_in_scope_q(**relationships) & Q(
        submission__isnull=True, contact__isnull=True, opportunity__isnull=True,
        company__isnull=False,
    )
    rows = {}
    for key, model in (('attachments', CrmAttachment), ('tasks', Task), ('activities', Activity)):
        query = model.objects.filter(site=item.site).filter(scope)
        if key == 'attachments':
            query = query.filter(status='active')
        # Shared metadata can be relevant even when no private file is stored.
        # Hash values only; the UI/export receives counts and an opaque digest.
        rows[key] = list(query.order_by('pk').values())
    encoded = json.dumps({'request': item.pk, 'site': item.site_id, 'rows': rows},
        sort_keys=True, default=str, separators=(',', ':')).encode('utf-8')
    counts = {key: len(value) for key, value in rows.items()}
    return {'counts': counts, 'total': sum(counts.values()),
        'version': hashlib.sha256(encoded).hexdigest(),
        'reason': '仅有企业关联，不能据此确认个人归属；不自动导出或清理，需人工核对。'}


def verify_company_shared_review(*, item, relationships, actor, confirmed=False, version='', note=''):
    review = company_shared_review(item=item, relationships=relationships)
    if not review['total']:
        return None
    if confirmed is not True or not str(note or '').strip():
        raise ValidationError({'shared_review_confirmed':
            '公司共享资料待核对。请先核对其中的个人资料、填写处理依据，再确认已核对。'})
    if str(version or '') != review['version']:
        raise ValidationError({'shared_review_confirmed':
            '公司共享资料已变化，请刷新并核对当前范围后再确认。'})
    return {**review, 'reviewed_by_user_id': actor.pk,
        'reviewed_at': timezone.now().isoformat(), 'note': str(note).strip()}
