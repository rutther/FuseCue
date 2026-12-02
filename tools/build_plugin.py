"""Build an offline signed first-party plugin with the production verifier."""
import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'apps/crm'))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('source', type=Path)
    parser.add_argument('--signing-key', type=Path, required=True, help='Private Ed25519 PEM, kept outside source and artifacts')
    parser.add_argument('--key-id', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    from pluginhost.first_party import build_source_bundle
    from pluginhost.bootstrap import HOST_API
    if args.output.exists():
        raise SystemExit('Refusing to overwrite an existing release artifact')
    key = load_pem_private_key(args.signing_key.read_bytes(), password=None)
    data = build_source_bundle(args.source, signing_key=key, key_id=args.key_id, host_api=HOST_API)
    # Exclusive publication prevents replacing a previously reviewed package.
    with args.output.open('xb') as stream:
        stream.write(data)
    import hashlib
    print(args.output.resolve())
    print('sha256=' + hashlib.sha256(data).hexdigest())


if __name__ == '__main__':
    main()
