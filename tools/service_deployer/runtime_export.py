"""Build-identity export of a source-bound, signed, untagged runtime archive."""
import json
from pathlib import Path
import re
import subprocess
import tempfile
from .distribution import _publish
from .image_builder import prepare_context
from .image_contract import verify_image
from .runtime_release import DOMAIN, runtime_document, verify_runtime
from .signatures import verify_ed25519
from .storage import _checked_directory


def export_release(bundle, receipt, publisher_key, signing_key, destination, *, runner=subprocess.run):
    destination = Path(destination)
    _checked_directory(destination.parent)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError('不能覆盖已有运行发行物。')
    fields = {'schema_version', 'image_id', 'platform', 'source_digest', 'bundle_digest', 'recipe_digest',
              'version', 'python_base', 'postgres_base'}
    if (not isinstance(receipt, dict) or fields - set(receipt) or set(receipt) - fields - {'scope'}
            or type(receipt['schema_version']) is not int or receipt['schema_version'] != 1
            or receipt['platform'] != 'linux/amd64' or not isinstance(receipt['image_id'], str)
            or not re.fullmatch('sha256:[a-f0-9]{64}', receipt['image_id'])):
        raise ValueError('镜像构建凭证无效。')
    try:
        proof = DOMAIN + b'build-key-check'
        verify_ed25519(proof, signing_key.sign(proof), publisher_key)
    except Exception:
        raise ValueError('运行发行签名身份与外部批准发布者不匹配。') from None
    with tempfile.TemporaryDirectory(prefix='.runtime-export-', dir=destination.parent) as temporary:
        root = Path(temporary)
        context = prepare_context(bundle, root / 'context', publisher_key)
        expected = {'source_digest': context.bundle.release.digest, 'bundle_digest': context.bundle.digest,
            'recipe_digest': context.recipe_digest, 'version': context.bundle.release.version,
            'python_base': context.bundle.images['python'], 'postgres_base': context.bundle.images['postgres']}
        if any(receipt[key] != value for key, value in expected.items()):
            raise ValueError('镜像凭证与批准源码、依赖或构建配方不匹配。')
        def inspect():
            row = runner(['docker', 'image', 'inspect', receipt['image_id']], capture_output=True, timeout=20)
            if row.returncode or len(row.stdout) > 1024**2:
                raise ValueError('运行镜像实际身份不可核验。')
            data = json.loads(row.stdout)
            if not isinstance(data, list) or len(data) != 1:
                raise ValueError('运行镜像实际状态无效。')
            verify_image(data[0], receipt['image_id'], context.labels)
        try:
            inspect()
            output = root / 'release'
            output.mkdir(mode=0o700)
            archive = output / 'runtime.tar'
            row = runner(['docker', 'image', 'save', '--output', str(archive), receipt['image_id']],
                         capture_output=True, timeout=600)
            if row.returncode:
                raise ValueError('运行镜像导出失败。')
            document = runtime_document(archive, image_id=receipt['image_id'],
                **{key: receipt[key] for key in ('version', 'source_digest', 'bundle_digest', 'recipe_digest')})
            signature = signing_key.sign(DOMAIN + document)
            release = verify_runtime(archive, document, signature, publisher_key, verifier=verify_ed25519)
            inspect()
            context.revalidate()
            (output / 'runtime.json').write_bytes(document)
            (output / 'runtime.sig').write_bytes(signature)
            for path in output.iterdir():
                path.chmod(0o444)
            _publish(output, destination)
            return {'image_id': release.image_id, 'manifest_digest': release.digest,
                    'archive_sha256': release.archive_sha256, 'archive_bytes': release.archive_bytes,
                    'production_deployment': False}
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, TypeError, AttributeError):
            raise ValueError('运行发行导出未通过完整核验。') from None
