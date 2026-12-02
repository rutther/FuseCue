"""Deterministic first-party distribution builder; never writes signing keys."""
from __future__ import annotations

import base64
import hashlib
import io
import stat
import zipfile

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .artifacts import (
    ArchiveLimits, BundleError, SIGNATURE_DOMAIN, TrustRoot, _path,
    canonical_json, verify_bundle,
)


def build_bundle(descriptor, payload, *, signing_key, key_id, host_api, limits=None):
    """Build a .ncpkg in memory and validate against the reader's exact policy.

    descriptor excludes ``files``: hashes are always derived from actual bytes.
    The caller owns key storage and output publication. Ed25519 and fixed ZIP
    metadata make identical inputs reproducible without timestamps or paths.
    """
    limits = limits or ArchiveLimits()
    if not isinstance(signing_key, Ed25519PrivateKey):
        raise BundleError('构建需要Ed25519签名密钥对象')
    if not isinstance(descriptor, dict) or 'files' in descriptor:
        raise BundleError('构建描述不应包含预计算的files摘要')
    if not isinstance(payload, dict) or not payload or len(payload) > limits.max_files - 2:
        raise BundleError('构建载荷为空或文件数超限')
    snapshot = {}
    total = 0
    for name, body in payload.items():
        _path(name)
        if not isinstance(body, bytes) or len(body) > limits.max_file_bytes:
            raise BundleError('构建载荷必须是限额内的字节串')
        total += len(body)
        snapshot[name] = body
    if total > limits.max_expanded_bytes:
        raise BundleError('构建载荷总大小超出限制')
    manifest = {**descriptor, 'files': {
        name: hashlib.sha256(body).hexdigest() for name, body in snapshot.items()
    }}
    manifest_bytes = canonical_json(manifest)
    signature_bytes = canonical_json({
        'algorithm': 'Ed25519', 'key_id': key_id,
        'signature': base64.b64encode(signing_key.sign(SIGNATURE_DOMAIN + manifest_bytes)).decode('ascii'),
    })
    entries = {**snapshot, 'manifest.json': manifest_bytes, 'signature.json': signature_bytes}
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_STORED, allowZip64=False) as archive:
        for name, body in sorted(entries.items()):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(info, body)
    data = output.getvalue()
    public = signing_key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    verify_bundle(data, {key_id: TrustRoot(public_key=public)}, host_api=host_api, limits=limits)
    return data
