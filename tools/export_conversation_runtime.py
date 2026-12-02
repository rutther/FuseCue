"""Export/sign a source-bound runtime without pushing or deploying it."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from tools.service_deployer.control_files import file_bytes
from tools.service_deployer.runtime_export import export_release


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', type=Path, required=True)
    parser.add_argument('--receipt', type=Path, required=True)
    parser.add_argument('--publisher-key', type=Path, required=True)
    parser.add_argument('--signing-key', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    public = file_bytes(args.publisher_key.absolute(), trusted=True, limit=32)
    signing = Ed25519PrivateKey.from_private_bytes(file_bytes(args.signing_key.absolute(), private=True, limit=32))
    receipt = json.loads(file_bytes(args.receipt.absolute(), trusted=True, limit=8192))
    result = export_release(args.bundle.absolute(), receipt, public, signing, args.output.absolute())
    print(json.dumps(result))


if __name__ == '__main__':
    main()
