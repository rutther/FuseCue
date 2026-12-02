"""Administrator-only historical references, separate from customer imports."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods
from urllib.parse import urlencode
from leads.models import CustomerImportBatch, CustomerImportRow, Company
from leads.customer_reference_review import review_reference
from leads.customer_import_services import CustomerImportError
from leads.reference_archive import MAX_BYTES, NAMESPACE, preview_residual_archive, confirm_residual_archive
from .capabilities import SalesCapability, require_sales, can_sales
from .customer_pool_views import _context
from .payloads import default_site_locale


@login_required
@require_http_methods(['GET', 'POST'])
def customer_references(request):
    require_sales(request.user, SalesCapability.POOL_IMPORT)
    site, locale = default_site_locale(None)
    review_target = None
    review_page = None
    if request.method == 'POST':
        try:
            if request.POST.get('action') == 'review':
                row_id = int(request.POST.get('row_id') or 0)
                if not 0 < row_id <= 9223372036854775807:
                    raise Http404
                review_target = CustomerImportRow.objects.select_related('batch').get(
                    pk=row_id, batch__site=site, batch__namespace=NAMESPACE)
                # Derive the real page from the row, not a client-supplied batch/page.
                review_page = (review_target.batch.rows.filter(row_number__lt=review_target.row_number).count() // 10) + 1
                row = review_reference(site=site, actor=request.user, row_id=row_id,
                    status=request.POST.get('review_status'),
                    company_ids=[int(pk) for pk in request.POST.getlist('company_ids')],
                    reason=request.POST.get('reason', ''),
                    expected_revision=int(request.POST.get('revision') or 0))
                batch = row.batch
                messages.success(request, '资料分类已记录；未改变客户核验、联系许可或业务状态。')
            elif request.POST.get('action') == 'confirm':
                try:
                    batch_id = int(request.POST.get('batch_id') or 0)
                except ValueError:
                    raise Http404
                if not 0 < batch_id <= 9223372036854775807:
                    raise Http404
                batch = confirm_residual_archive(site=site, actor=request.user, batch_id=batch_id)
                messages.success(request, '资料已保存，归属仍待确认；未新增客户。')
            elif request.POST.get('action') == 'preview':
                upload = request.FILES.get('file')
                if not upload or upload.size > MAX_BYTES:
                    raise CustomerImportError('请选择不超过 20 MB 的 Excel 工作簿或工作簿 ZIP 包。', code='file_size_invalid')
                batch = preview_residual_archive(site=site, actor=request.user,
                    file_bytes=upload.read(MAX_BYTES + 1), original_name=upload.name).batch
            else:
                raise Http404
            params = {'batch': batch.pk}
            if review_page:
                params.update(page=review_page, company_query=request.GET.get('company_query', '')[:200])
            return redirect(reverse('console:customer_references') + '?' + urlencode(params))
        except (CustomerImportBatch.DoesNotExist, CustomerImportRow.DoesNotExist):
            raise Http404
        except (CustomerImportError, ValueError) as error:
            if request.POST.get('action') == 'review':
                messages.error(request, str(error) if isinstance(error, CustomerImportError) else '处理参数无效，请重新选择。')
            else:
                messages.error(request, '资料包或批次校验失败，未确认保存。请检查文件及所选批次。')
    batches = CustomerImportBatch.objects.filter(site=site, namespace=NAMESPACE).order_by('-created_at', '-pk')
    selected = None
    rows = None
    review_filter = request.GET.get('review_filter', 'all')
    if review_filter not in {'all', 'unassigned', 'public_reference', 'linked'}:
        review_filter = 'all'
    if review_target:
        review_filter = 'all'  # Always show the failed form, even if its state changed.
    review_counts = dict(unassigned=0, public_reference=0, linked=0)
    selected_id = review_target.batch_id if review_target else request.GET.get('batch')
    if selected_id:
        try:
            batch_id = int(selected_id)
            if not 0 < batch_id <= 9223372036854775807:
                raise ValueError
            selected = batches.get(pk=batch_id)
        except (ValueError, CustomerImportBatch.DoesNotExist):
            raise Http404
        selected_ids = []
        for pk, state in selected.rows.values_list('pk', 'result_json__review_status'):
            state = state if state in review_counts else 'unassigned'
            review_counts[state] += 1
            if review_filter == 'all' or state == review_filter:
                selected_ids.append(pk)
        rows = Paginator(selected.rows.filter(pk__in=selected_ids).order_by('row_number', 'pk'), 10).get_page(review_page or request.GET.get('page'))
    query = request.GET.get('company_query', '').strip()[:200]
    can_review = can_sales(request.user, SalesCapability.POOL_REVIEW)
    choices = []
    if can_review and query:
        choices = [c for c in Company.objects.filter(site=site, name__icontains=query).order_by('name', 'pk')[:50]
                   if can_sales(request.user, SalesCapability.POOL_REVIEW, record=c)]
    if rows:
        for row in rows:
            row.review_label = {'linked': '已关联客户', 'public_reference': '公共参考'}.get(
                row.result_json.get('review_status'), '待确认归属')
            row.linked_customers = [c for c in Company.objects.filter(site=site,
                pk__in=row.result_json.get('linked_company_ids', [])).order_by('name')
                if can_sales(request.user, SalesCapability.POOL_REVIEW, record=c)]
            row.draft_status = row.result_json.get('review_status', 'unassigned')
            row.draft_reason = ''
            row.draft_ids = row.result_json.get('linked_company_ids', [])
            row.review_failed = bool(review_target and review_target.pk == row.pk)
            if row.review_failed:
                row.draft_status = request.POST.get('review_status', 'unassigned')
                row.draft_reason = request.POST.get('reason', '')[:2000]
                row.draft_ids = [int(pk) for pk in request.POST.getlist('company_ids')[:50]
                                 if pk.isascii() and pk.isdigit() and len(pk) <= 19
                                 and 0 < int(pk) <= 9223372036854775807]
            selected_choices = [c for c in Company.objects.filter(site=site, pk__in=row.draft_ids)
                                if can_sales(request.user, SalesCapability.POOL_REVIEW, record=c)]
            row.company_choices = list({c.pk: c for c in [*selected_choices, *choices]}.values())
    workspace = {'pool_url': reverse('console:customer_pool'), 'selected': selected, 'rows': rows,
        'review_counts': review_counts, 'review_filter': review_filter,
        'company_query': query, 'company_choices': choices, 'can_review': can_review,
        'history': Paginator(batches, 20).get_page(request.GET.get('history_page'))}
    if rows is not None:
        paging = {'batch': selected.pk, 'review_filter': review_filter, 'company_query': query}
        workspace['previous_url'] = '?' + urlencode({**paging, 'page': rows.previous_page_number()}) if rows.has_previous() else ''
        workspace['next_url'] = '?' + urlencode({**paging, 'page': rows.next_page_number()}) if rows.has_next() else ''
    response = render(request, 'console/v2/pages/customer_references.html',
        _context(request, workspace=workspace, locale=locale))
    response['Cache-Control'] = 'private, no-store'
    return response
