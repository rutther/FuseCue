"""Build a small self-contained Python entry with approved pure packaging code.

The operator must trust this entry artifact before execution. Its public-key
argument is external; no signing secret, customer data, Django or website code
is bundled. OpenSSL 3 and local Docker remain declared OS prerequisites.
"""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
MODULES = ('storage', 'capacity', 'state', 'agent', 'control_protocol', 'control_files', 'signatures', 'release',
           'distribution', 'image_contract', 'image_builder', 'pg_client', 'oci_attestation', 'oci_layout', 'runtime_release',
           'control_environment', 'control_identity', 'control_profile', 'control_supervisor',
           'docker_control', 'docker_network', 'network_policy', 'bootstrap_cli')


def build(wheel, provenance, output):
    wheel, provenance, output = Path(wheel), Path(provenance), Path(output)
    approved = json.loads(provenance.read_text(encoding='utf-8'))
    rows = [row for row in approved.get('files', []) if row['filename'] == wheel.name]
    if (approved.get('result') != 'passed' or len(rows) != 1 or not wheel.name.startswith('packaging-')
            or hashlib.sha256(wheel.read_bytes()).hexdigest() != rows[0]['sha256']):
        raise ValueError('Bootstrap pure dependency is not the approved wheel')
    files = {'__main__.py': b'from tools.service_deployer.bootstrap_cli import main\nmain()\n',
             'tools/__init__.py': b'', 'tools/service_deployer/__init__.py': b''}
    for name in MODULES:
        files['tools/service_deployer/' + name + '.py'] = (ROOT / 'tools/service_deployer' / (name + '.py')).read_bytes()
    with zipfile.ZipFile(wheel) as archive:
        for member in archive.infolist():
            name = PurePosixPath(member.filename)
            if name.is_absolute() or '..' in name.parts or '\\' in member.filename or member.file_size > 2 * 1024**2:
                raise ValueError('Bootstrap dependency member refused')
            if member.filename.startswith('packaging/') and member.filename.endswith('.py'):
                files[member.filename] = archive.read(member)
            elif '.dist-info/licenses/' in member.filename and not member.is_dir():
                files['licenses/packaging/' + name.name] = archive.read(member)
    if not {'packaging/__init__.py', 'packaging/utils.py'} <= set(files):
        raise ValueError('Bootstrap pure dependency incomplete')
    with output.open('xb') as stream:
        with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            for name, body in sorted(files.items()):
                info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
                info.external_attr = 0o100444 << 16
                archive.writestr(info, body, compress_type=zipfile.ZIP_DEFLATED)
    return hashlib.sha256(output.read_bytes()).hexdigest()


def sign_bootstrap(entry, signing_key, signature_output):
    """Detached raw Ed25519 signature, verifiable by OS OpenSSL before Python.

    The trust anchor is still supplied independently by the operator. No key
    or key registration is embedded in the entry or signature output.
    """
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from tools.service_deployer.control_files import file_bytes
    entry, signing_key, signature_output = Path(entry), Path(signing_key), Path(signature_output)
    if signature_output.exists() or signature_output.is_symlink():
        raise FileExistsError('Cannot replace an existing bootstrap signature')
    body = file_bytes(entry.absolute(), trusted=True, limit=2 * 1024**2)
    with zipfile.ZipFile(entry) as archive:
        if not {'__main__.py', 'tools/service_deployer/bootstrap_cli.py'} <= set(archive.namelist()):
            raise ValueError('Bootstrap entry members are incomplete')
    key = Ed25519PrivateKey.from_private_bytes(file_bytes(signing_key.absolute(), private=True, limit=32))
    with signature_output.open('xb') as stream:
        stream.write(key.sign(body))
    signature_output.chmod(0o444)
    return {'entry_sha256': hashlib.sha256(body).hexdigest(),
            'publisher_key_sha256': hashlib.sha256(key.public_key().public_bytes_raw()).hexdigest()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--packaging-wheel', type=Path, required=True)
    parser.add_argument('--approved-provenance', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--signing-key', type=Path)
    parser.add_argument('--signature-output', type=Path)
    args = parser.parse_args()
    if bool(args.signing_key) != bool(args.signature_output):
        parser.error('Detached signing requires both --signing-key and --signature-output')
    if args.signature_output and args.signature_output.exists():
        raise FileExistsError('Cannot replace an existing bootstrap signature')
    digest = build(args.packaging_wheel, args.approved_provenance, args.output)
    signed = sign_bootstrap(args.output, args.signing_key, args.signature_output) if args.signing_key else None
    print(json.dumps({'bootstrap': str(args.output), 'sha256': digest, 'requires_existing_website': False,
                     'detached_signature': str(args.signature_output) if signed else None,
                     'publisher_key_sha256': signed['publisher_key_sha256'] if signed else None,
                     'os_prerequisites': ['Python 3.10+', 'OpenSSL 3+', 'local Docker for image build/import']}))


if __name__ == '__main__':
    main()
