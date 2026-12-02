"""Synthetic real wheel files; inspection must never import their Python code."""
import base64
import csv
import hashlib
import io
import zipfile


def make_wheel(*, name='acme-insights', version='1.0.0', package='acme_insights',
               extra=None, requirements=(), python_requires='>=3.11', wheel_metadata=None, record_override=None):
    distribution = name.replace('-', '_')
    dist_info = f'{distribution}-{version}.dist-info'
    metadata = f'Metadata-Version: 2.3\nName: {name}\nVersion: {version}\nRequires-Python: {python_requires}\n'
    metadata += ''.join(f'Requires-Dist: {value}\n' for value in requirements)
    files = {
        package + '/__init__.py': b'raise AssertionError("verification imported plugin code")\n',
        package + '/apps.py': b'class InsightsConfig: pass\n',
        dist_info + '/METADATA': metadata.encode(),
        dist_info + '/WHEEL': wheel_metadata or b'Wheel-Version: 1.0\nGenerator: isolated-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n',
    }
    files.update(extra or {})
    record_path = dist_info + '/RECORD'
    record = io.StringIO(newline='')
    writer = csv.writer(record, lineterminator='\n')
    for path, body in sorted(files.items()):
        digest = base64.urlsafe_b64encode(hashlib.sha256(body).digest()).rstrip(b'=').decode()
        writer.writerow([path, 'sha256=' + digest, len(body)])
    writer.writerow([record_path, '', ''])
    files[record_path] = record.getvalue().encode() if record_override is None else record_override
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_STORED) as archive:
        for path, body in sorted(files.items()):
            archive.writestr(path, body)
    return f'{distribution}-{version}-py3-none-any.whl', output.getvalue()
