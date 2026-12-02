"""Verify a signed distribution and build the fixed local runtime image.

Runs only as an approved build/deployment identity with Docker. Does not push,
publish a production signature, or access customer/platform data.
"""
import argparse
import json
from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.service_deployer.configuration import file_bytes
from tools.service_deployer.image_builder import prepare_context, build_image


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', type=Path, required=True)
    parser.add_argument('--publisher-key', type=Path, required=True)
    parser.add_argument('--context', type=Path, required=True)
    parser.add_argument('--receipt', type=Path, required=True)
    args = parser.parse_args()
    if args.receipt.exists():
        raise ValueError('不能覆盖已有构建凭证。')
    public = file_bytes(args.publisher_key.absolute(), trusted=True, limit=32)
    context = prepare_context(args.bundle.absolute(), args.context.absolute(), public)
    result = build_image(context)
    result['scope'] = 'inspected local runtime image; unsigned build receipt, not a production image release'
    with args.receipt.open('x', encoding='utf-8') as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
    print(json.dumps({'image_id': result['image_id'], 'receipt': str(args.receipt), 'production_deployment': False}))


if __name__ == '__main__':
    main()
