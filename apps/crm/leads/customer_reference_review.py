"""Explicit reference classification; never publishes or changes a customer."""
from django.db import transaction
from django.utils import timezone
from console.capabilities import SalesCapability, require_sales
from .customer_import_services import CustomerImportError
from .reference_archive import confirm_residual_archive
from .models import Company, CustomerImportRow


def review_reference(*, site, actor, row_id, status, company_ids, reason, expected_revision):
    require_sales(actor, SalesCapability.POOL_IMPORT)
    require_sales(actor, SalesCapability.POOL_REVIEW)
    if (status not in {'unassigned', 'public_reference', 'linked'}
            or not isinstance(reason, str) or not 5 <= len(reason.strip()) <= 2000
            or type(expected_revision) is not int or expected_revision < 0
            or not isinstance(company_ids, list)
            or any(type(pk) is not int or not 0 < pk <= 9223372036854775807 for pk in company_ids)
            or len(company_ids) != len(set(company_ids)) or len(company_ids) > 50
            or (status == 'linked') != bool(company_ids)):
        raise CustomerImportError('请提供有效分类、关联客户和处理依据。', code='reference_review_invalid')
    ids = sorted(company_ids)
    with transaction.atomic():
        # Same site-first locking order as retention confirmation.
        type(site).objects.select_for_update().only('pk').get(pk=site.pk)
        row = CustomerImportRow.objects.select_for_update().select_related('batch').get(
            pk=row_id, batch__site=site)
        if row.batch.status != 'succeeded' or not row.result_json.get('retained'):
            raise CustomerImportError('请先确认保存资料。', code='reference_not_retained')
        # Revalidate original cells and provenance, without altering the immutable payload.
        confirm_residual_archive(site=site, actor=actor, batch_id=row.batch_id)
        companies = list(Company.objects.filter(site=site, pk__in=ids).order_by('pk'))
        if len(companies) != len(ids):
            raise CustomerImportError('关联客户不属于本站。', code='reference_target_invalid')
        for company in companies:
            require_sales(actor, SalesCapability.POOL_REVIEW, record=company)
        result = dict(row.result_json)
        history = list(result.get('review_history', []))
        revision = len(history)
        decision = {'status': status, 'company_ids': ids, 'reason': reason.strip()}
        if revision != expected_revision:
            # A lost response can be retried, but a stale conflicting decision cannot overwrite.
            last = history[-1] if history else {}
            if (revision == expected_revision + 1 and last.get('actor_id') == actor.pk
                    and all(last.get(k) == v for k, v in decision.items())):
                return row
            raise CustomerImportError('资料处理状态已变化，请刷新后重试。', code='reference_review_conflict')
        history.append({**decision, 'actor_id': actor.pk, 'at': timezone.now().isoformat(),
                        'revision': revision + 1, 'content_sha256': row.row_key})
        # company/status/payload and original retention receipt remain unchanged.
        row.result_json = {**result, 'review_history': history, 'review_status': status,
                           'linked_company_ids': ids, 'review_revision': revision + 1}
        row.save(update_fields=['result_json', 'updated_at'])
        return row
