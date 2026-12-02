"""Build only the explicitly allowlisted independent-service distribution.

No key generation, server changes or package installation. The signing seed is
an external 32-byte Ed25519 private file; never copied into the output.
"""
import argparse
import json
from pathlib import Path
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from tools.service_deployer.configuration import file_bytes
from tools.service_deployer.distribution import build_bundle


def stage_source(destination, *, root=ROOT):
    """No repository-wide copy: customer data/private history are out of scope."""
    for source, target in [(root / 'services/conversations', destination),
            (root / 'plugins/siteos-conversations/src/siteos_conversations', destination / 'siteos_conversations'),
            (root / 'plugins/siteos-whatsapp/src/siteos_whatsapp', destination / 'siteos_whatsapp'),
            (root / 'plugins/siteos-conversations/assets', destination / 'assets'),
            (root / 'tools/service_deployer', destination / 'tools/service_deployer')]:
        for path in source.rglob('*'):
            if path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction()):
                raise ValueError('不能通过链接收集发行源码。')
            dependency_contract=path==root/'services/conversations/requirements-source.txt'
            if (path.is_file() and (path.suffix in {'.py', '.html', '.css', '.js'} or dependency_contract)
                    and not {'service_tests', '__pycache__'} & set(path.relative_to(source).parts)):
                if path.stat().st_nlink != 1:
                    raise ValueError('发行源码不能使用硬链接。')
                result = target / path.relative_to(source)
                result.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--wheelhouse', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--signing-key', type=Path, required=True)
    parser.add_argument('--version', required=True)
    parser.add_argument('--python-image', required=True)
    parser.add_argument('--postgres-image', required=True)
    parser.add_argument('--required-bytes', type=int, default=512 * 1024**2)
    args = parser.parse_args()
    key = Ed25519PrivateKey.from_private_bytes(file_bytes(args.signing_key.resolve(), private=True, limit=32))
    output = args.output.absolute()
    with tempfile.TemporaryDirectory(prefix='.conversation-build-', dir=output.parent) as temporary:
        source = Path(temporary) / 'source'
        source.mkdir()
        stage_source(source)
        digest = build_bundle(source, args.wheelhouse.absolute(), output, version=args.version,
            images={'python': args.python_image, 'postgres': args.postgres_image},
            signing_key=key, required_bytes=args.required_bytes,
            capabilities=('pg-install-fence-v1','pg-install-receipt-v1','pg-backup-client-v1',
                'restore-local-activation-v1','service-compatible-upgrade-v1','service-native-state-inspection-v1',
                'service-channel-switch-maintenance-v1'))
    print(json.dumps({'bundle': str(output), 'manifest_digest': digest,
                     'scope': 'signed source and offline wheels; image build and deployment are separate'}))


if __name__ == '__main__':
    main()
