"""Preview, retain and classify customer reference workbooks without creating leads."""
from hashlib import sha256
from io import BytesIO
import json
from pathlib import PurePosixPath
from zipfile import BadZipFile, ZipFile
from xml.etree.ElementTree import ParseError

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.utils.cell import coordinate_to_tuple
from defusedxml.ElementTree import iterparse
from defusedxml.common import DefusedXmlException
from django.db import transaction

from console.capabilities import SalesCapability, require_sales
from .models import CustomerImportBatch, CustomerImportRow
from .customer_import_services import CustomerImportError, ImportPreviewResult, _inspect_xlsx_archive

MAX_BYTES = 20 * 1024 * 1024
MAX_EXPANDED = 64 * 1024 * 1024
NAMESPACE = 'customer_reference'
VERSION = 'reference-workbook-v1'


def version_key(body):
    return sha256(json.dumps(body, sort_keys=True, ensure_ascii=True, allow_nan=False).encode()).hexdigest()


def _workbooks(data, filename):
    if len(data) > MAX_BYTES:
        raise ValueError('file_size_invalid')
    if filename.lower().endswith('.xlsx'):
        yield filename, data
        return
    if not filename.lower().endswith('.zip'):
        raise ValueError('workbook_type_invalid')
    with ZipFile(BytesIO(data)) as archive:
        files = [f for f in archive.infolist() if not f.is_dir()]
        if not 1 <= len(files) <= 64 or sum(f.file_size for f in files) > MAX_EXPANDED:
            raise ValueError('archive_too_large')
        for f in files:
            path = PurePosixPath(f.filename)
            if (path.is_absolute() or '..' in path.parts or not path.name.lower().endswith('.xlsx')
                    or f.file_size > MAX_BYTES or f.flag_bits & 1):
                raise ValueError('workbook_type_invalid')
            yield path.name, archive.read(f)


def _sheet_bounds(raw, budget):
    # Read actual cell and row positions. Spreadsheet dimensions may be stale.
    with ZipFile(BytesIO(raw)) as archive:
        budget['expanded'] -= sum(f.file_size for f in archive.infolist())
        if budget['expanded'] < 0:
            raise ValueError('archive_too_large')
        for item in archive.namelist():
            if not (item.startswith('xl/worksheets/') and item.endswith('.xml') and '/' not in item[14:]):
                continue
            rows = cols = 0
            with archive.open(item) as stream:
                for _, element in iterparse(stream, events=('end',)):
                    tag = element.tag.rsplit('}', 1)[-1]
                    if tag == 'c':
                        row, col = coordinate_to_tuple(element.attrib['r'])
                        rows, cols = max(rows, row), max(cols, col)
                    elif tag == 'row':
                        rows = max(rows, int(element.attrib.get('r', 0)))
                    element.clear()
            budget['positions'] -= rows * max(1, cols)
            if budget['positions'] < 0:
                raise ValueError('workbook_too_many_cells')


def read_reference_versions(data, filename):
    versions = {}
    budget = {'positions': 500000, 'expanded': MAX_EXPANDED}
    for name, raw in _workbooks(data, filename):
        _inspect_xlsx_archive(raw, max_uncompressed_bytes=MAX_EXPANDED)
        _sheet_bounds(raw, budget)
        digest = sha256(raw).hexdigest()
        book = load_workbook(BytesIO(raw), read_only=True, data_only=False, keep_links=False)
        try:
            for sheet in book.worksheets:
                sheet.reset_dimensions()
                cells = []
                for row in sheet.iter_rows():
                    for cell in row:
                        if cell.value is None:
                            continue
                        value = cell.value.isoformat() if hasattr(cell.value, 'isoformat') else cell.value
                        cells.append({'coordinate':cell.coordinate, 'type':cell.data_type, 'value':value})
                body = {'sheet':sheet.title, 'cells':cells}
                version = versions.setdefault(version_key(body), {**body, 'origins':[]})
                version['origins'].append({'sha256':digest, 'sheet':sheet.title, 'name':name})
        finally:
            book.close()
    if not versions:
        raise ValueError('no_worksheets')
    return versions


def preview_residual_archive(*, site, actor, file_bytes, original_name):
    require_sales(actor, SalesCapability.POOL_IMPORT)
    try:
        versions = read_reference_versions(file_bytes, original_name)
    except (BadZipFile, KeyError, ValueError, TypeError, InvalidFileException, ParseError, DefusedXmlException, OSError) as error:
        raise CustomerImportError('无法读取工作表，请检查文件格式、大小和单元格范围。', code='reference_workbook_invalid') from error
    digest = sha256(file_bytes).hexdigest()
    with transaction.atomic():
        type(site).objects.select_for_update().only('pk').get(pk=site.pk)
        previous = CustomerImportBatch.objects.filter(site=site, namespace=NAMESPACE,
            adapter_version=VERSION, file_sha256=digest).first()
        if previous is not None:
            return ImportPreviewResult(batch=previous, replayed=True)
        batch = CustomerImportBatch.objects.create(site=site, created_by=actor,
            namespace=NAMESPACE, adapter_version=VERSION, source_type='research',
            file_sha256=digest, original_name=str(original_name or '')[:500], status='preview',
            counts_json={'source_rows': len(versions), 'company_rows': 0, 'contact_rows': 0,
                'new': 0, 'supplement': 0, 'unchanged': 0, 'quarantined': len(versions), 'rejected': 0,
                'reference_versions': len(versions), 'unassigned_versions': len(versions),
                'reference_payload_sha256': version_key(versions),
                'source_sheets': sum(len(v['origins']) for v in versions.values())})
        for number, (key, item) in enumerate(versions.items(), 1):
            CustomerImportRow.objects.create(batch=batch, row_key=key, row_number=number,
                payload_json={'kind': NAMESPACE, 'version': item}, status='quarantined',
                company=None, message='历史资料待确认归属；不是客户、核验或跟进记录。')
        return ImportPreviewResult(batch=batch, replayed=False)


def confirm_residual_archive(*, site, actor, batch_id):
    """Confirm retention only. Unassigned rows are never promoted to customers."""
    from django.db import transaction
    from django.utils import timezone
    from console.capabilities import SalesCapability, require_sales
    from .models import CustomerImportBatch
    from .customer_import_services import CustomerImportError
    require_sales(actor, SalesCapability.POOL_IMPORT)
    with transaction.atomic():
        type(site).objects.select_for_update().only('pk').get(pk=site.pk)
        batch = CustomerImportBatch.objects.select_for_update().get(pk=batch_id, site=site)
        if batch.namespace != NAMESPACE or batch.adapter_version != VERSION:
            raise CustomerImportError('不是历史参考资料批次。', code='reference_batch_mismatch')
        if batch.status not in {'preview', 'succeeded'}:
            raise CustomerImportError('资料批次当前不可确认。', code='reference_batch_not_ready')
        rows = list(batch.rows.select_for_update().order_by('row_number', 'id'))
        versions = {}
        try:
            for row in rows:
                payload = row.payload_json
                if (row.company_id is not None or row.status != 'quarantined'
                        or set(payload) != {'kind', 'version'} or payload['kind'] != NAMESPACE):
                    raise ValueError('row_changed')
                item = payload['version']
                if set(item) != {'sheet', 'cells', 'origins'}:
                    raise ValueError('version_changed')
                if version_key({'sheet': item['sheet'], 'cells': item['cells']}) != row.row_key:
                    raise ValueError('content_changed')
                versions[row.row_key] = item
            counts = batch.counts_json
            if (len(versions) != len(rows) or len(rows) != counts['reference_versions']
                    or counts['company_rows'] != 0 or counts['contact_rows'] != 0
                    or counts['unassigned_versions'] != len(rows)
                    or sum(len(v['origins']) for v in versions.values()) != counts['source_sheets']
                    or version_key(versions) != counts['reference_payload_sha256']):
                raise ValueError('manifest_changed')
        except (KeyError, TypeError, ValueError) as error:
            raise CustomerImportError('资料内容或来源与预览不一致，未确认。',
                                      code='reference_preview_changed') from error
        if batch.status == 'succeeded':
            return batch
        confirmed_at = timezone.now()
        for row in rows:
            row.result_json = {'retained': True, 'assignment_status': 'unassigned',
                'confirmed_by': actor.pk, 'confirmed_at': confirmed_at.isoformat(),
                'content_sha256': row.row_key}
            row.message = '资料已保存，归属待确认；未新增客户或完成核验。'
            row.save(update_fields=['result_json', 'message', 'updated_at'])
        batch.counts_json = {**counts, 'retained_versions': len(rows), 'imported': 0, 'failed': 0}
        batch.status = 'succeeded'
        batch.completed_at = confirmed_at
        batch.save(update_fields=['counts_json', 'status', 'completed_at', 'updated_at'])
        return batch
