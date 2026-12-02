"""Compare local wheel bytes with the exact release's official PyPI file digest.

This is build provenance, not publisher-signature verification or runtime
compatibility. No downloaded package code is imported/executed by this command.
"""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from packaging.utils import parse_wheel_filename


def verify(root):
    records = []
    session = requests.Session()
    session.mount('https://', HTTPAdapter(max_retries=Retry(total=3, connect=3, read=3,
        status=3, backoff_factor=0.4, allowed_methods={'GET'}, status_forcelist={429, 502, 503, 504})))
    for path in sorted(root.iterdir()):
        if path.suffix != '.whl' or path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError('只允许普通wheel文件。')
        name, version, _, _ = parse_wheel_filename(path.name)
        url = f'https://pypi.org/pypi/{name}/{version}/json'
        with session.get(url, headers={'User-Agent': 'SiteOS-release-verifier/1'},
                         timeout=15, allow_redirects=False, stream=True) as response:
            if response.url != url or response.status_code != 200:
                raise ValueError('PyPI元数据来源无效。')
            body = bytearray()
            for chunk in response.iter_content(65536):
                body.extend(chunk)
                if len(body) > 4 * 1024**2:
                    raise ValueError('PyPI元数据超出限制。')
        files = [row for row in json.loads(body)['urls'] if row['filename'] == path.name]
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if len(files) != 1 or files[0]['digests']['sha256'] != digest or files[0].get('yanked'):
            raise ValueError('依赖摘要不匹配或已撤回。')
        records.append({'filename': path.name, 'sha256': digest, 'metadata_source': url,
                        'artifact_source': files[0]['url']})
    if not records:
        raise ValueError('缺少离线依赖。')
    session.close()
    return records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--wheelhouse', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        raise ValueError('不能覆盖旧来源证据。')
    records = verify(args.wheelhouse)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump({'scope': 'exact official PyPI wheel digest provenance; no code execution',
                   'result': 'passed', 'files': records}, stream, ensure_ascii=False, indent=2)
    print(json.dumps({'result': 'passed', 'wheels': len(records)}))


if __name__ == '__main__':
    main()
