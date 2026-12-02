"""Canonical public manifests and a standard OpenSSL Ed25519 verifier.

No Python third-party imports: the first trusted bootstrap can authenticate a
release before Django, cryptography, or any downloaded payload is executed.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from .control_files import checked_file


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def verify_ed25519(data, signature, public_key):
    """Normal installed runtime uses its pinned library; bootstrap can use OS OpenSSL."""
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ModuleNotFoundError as error:
        if not error.name.startswith('cryptography'):
            raise ValueError('签名验证依赖不可用。') from None
        return verify_openssl(data, signature, public_key)
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(signature, data)
    except Exception:
        raise ValueError('发行物发布者签名无效。') from None


def verify_openssl(data, signature, public_key, *, executable='/usr/bin/openssl', runner=subprocess.run):
    if (not isinstance(data, bytes) or len(data) > 1024 * 1024 or not isinstance(signature, bytes) or len(signature) != 64
            or not isinstance(public_key, bytes) or len(public_key) != 32):
        raise ValueError('发行签名材料无效。')
    checked_file(executable, trusted=True, limit=100 * 1024**2)
    try:
        version = runner([str(executable), 'version'], capture_output=True, timeout=5)
        if version.returncode or not re.match(rb'OpenSSL [3-9]\.', version.stdout):
            raise ValueError('可信引导需要OpenSSL 3或以上版本。')
        with tempfile.TemporaryDirectory(prefix='siteos-release-signature-') as temporary:
            root = Path(temporary)
            # RFC 8410 SubjectPublicKeyInfo for a raw Ed25519 public key.
            (root / 'publisher.der').write_bytes(bytes.fromhex('302a300506032b6570032100') + public_key)
            (root / 'document').write_bytes(data)
            (root / 'signature').write_bytes(signature)
            result = runner([str(executable), 'pkeyutl', '-verify', '-pubin', '-keyform', 'DER',
                '-inkey', str(root / 'publisher.der'), '-rawin', '-in', str(root / 'document'),
                '-sigfile', str(root / 'signature')], capture_output=True, timeout=10)
            if result.returncode:
                raise ValueError('发行物发布者签名无效。')
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError('可信签名验证工具不可用。') from None
