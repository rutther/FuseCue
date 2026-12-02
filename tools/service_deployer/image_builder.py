"""Build a fixed runtime recipe only after publisher verification of the bundle.

This is a deployment/build identity tool, never an arbitrary HTTP Dockerfile
endpoint. A returned receipt proves the inspected build; signing/exporting the
runtime image is a separate release step.
"""
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
import uuid
import os
from .distribution import unpack_bundle
from .image_contract import verify_image
from .release import verify_release
from .storage import _checked_directory
from . import pg_client


def _snapshot(root):
    result = {}
    for path in root.rglob('*'):
        if path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction()):
            raise ValueError('构建上下文不能包含链接。')
        if path.is_file():
            if path.stat().st_nlink != 1:
                raise ValueError('构建上下文不能包含硬链接。')
            result[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


@dataclass(frozen=True)
class BuildContext:
    root: Path
    bundle: object
    recipe_digest: str
    files: dict

    @property
    def labels(self):
        return {'siteos.conversations.bundle': self.bundle.digest,
                'siteos.conversations.source': self.bundle.release.digest,
                'siteos.conversations.recipe': self.recipe_digest}

    def revalidate(self):
        self.bundle.release.revalidate()
        if _snapshot(self.root) != self.files:
            raise ValueError('已验证的构建上下文发生变化。')


def prepare_context(bundle, destination, publisher_key, *, verifier=None):
    installed = unpack_bundle(bundle, destination, publisher_key, **({'verifier': verifier} if verifier else {}))
    # No user Dockerfile, build args, network URLs, credentials, or ONBUILD
    # instructions are accepted from HTTP/configuration fields.
    client_enabled = pg_client.CAPABILITY in installed.release.capabilities
    recipe = ((pg_client.stage(installed.images['postgres']) if client_enabled else '') + f'''FROM {installed.images['python']}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/srv/conversations
COPY wheels/ /opt/siteos-build/wheels/
COPY requirements.lock /opt/siteos-build/requirements.lock
RUN python -I -m pip --isolated install --disable-pip-version-check --no-index --only-binary=:all: --require-hashes --no-cache-dir --find-links /opt/siteos-build/wheels -r /opt/siteos-build/requirements.lock && python -I -m pip --isolated check && rm -rf /opt/siteos-build
COPY source/ /srv/conversations/
WORKDIR /srv/conversations
USER 10001:10001
EXPOSE 8000
ENTRYPOINT ["/usr/local/bin/python", "-B"]
CMD ["-m", "gunicorn", "service.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "1", "--timeout", "30"]
''')
    if client_enabled:
        recipe = recipe.replace('COPY source/ /srv/conversations/\n',
                                pg_client.RUNTIME + 'COPY source/ /srv/conversations/\n')
    recipe = recipe.encode()
    (installed.root / 'Dockerfile').write_bytes(recipe)
    (installed.root / '.dockerignore').write_text('*\n!Dockerfile\n!requirements.lock\n!wheels/\n!wheels/**\n!source/\n!source/**\n', encoding='utf-8')
    return BuildContext(installed.root, installed, hashlib.sha256(recipe).hexdigest(), _snapshot(installed.root))


def recover_context(bundle, destination, publisher_key, *, verifier=None):
    """Resume an interrupted verified build; never replace changed payloads."""
    destination = _checked_directory(Path(destination))
    with tempfile.TemporaryDirectory(prefix='.conversations-recover-', dir=destination.parent) as temporary:
        expected = prepare_context(bundle, Path(temporary) / 'expected', publisher_key, verifier=verifier)
        current = _snapshot(destination)
        missing = set(expected.files) - set(current)
        if (set(current) - set(expected.files) or missing - {'Dockerfile', '.dockerignore'}
                or any(digest != expected.files[name] for name, digest in current.items())):
            raise ValueError('已有构建目录发生变化，未覆盖任何现有内容。')
        for name in missing:
            with (destination / name).open('xb') as stream:
                stream.write((expected.root / name).read_bytes())
        release = verify_release(destination / 'source', (destination / 'release.json').read_bytes(),
            (destination / 'release.sig').read_bytes(), publisher_key, verifier=expected.bundle.release.verifier)
        installed = replace(expected.bundle, root=destination, release=release)
        result = BuildContext(destination, installed, expected.recipe_digest, expected.files)
        result.revalidate()
        return result


def build_image(context, *, runner=subprocess.run, extra_labels=None):
    context.revalidate()
    # COPY retains Unix modes. The signed application must be readable by
    # the runtime UID even when the operator unpacked it with umask 077.
    # Keep the enclosing private build directory and its metadata untouched.
    source = context.root / 'source'
    source.chmod(0o755)
    for path in source.rglob('*'):
        path.chmod(0o755 if path.is_dir() else 0o644)
    extra_labels = dict(extra_labels or {})
    if set(extra_labels) - {'siteos.plugin.native'} or any(not re.fullmatch('[a-f0-9]{12}', value) for value in extra_labels.values()):
        raise ValueError('构建标识无效。')
    labels = {**context.labels, **extra_labels}
    iid = context.root.parent / ('.image-result-' + uuid.uuid4().hex)
    try:
        args = ['docker', 'build', '--pull=false', '--network=none', '--platform=linux/amd64',
                '--iidfile', str(iid), '--file', str(context.root / 'Dockerfile')]
        for key, value in sorted(labels.items()):
            args += ['--label', key + '=' + value]
        result = runner([*args, str(context.root)], capture_output=True, timeout=300)
        if result.returncode:
            diagnostic = context.root.parent / ('.build-diagnostic-' + uuid.uuid4().hex)
            fd = os.open(diagnostic, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'wb') as output:
                output.write((result.stdout or b'') + (result.stderr or b''))
        if result.returncode or not iid.is_file() or iid.is_symlink() or iid.stat().st_size > 100:
            raise ValueError('运行镜像构建失败或缺少可信镜像ID。')
        identifier = iid.read_text().strip()
        if not re.fullmatch('sha256:[a-f0-9]{64}', identifier):
            raise ValueError('构建结果镜像ID无效。')
        result = runner(['docker', 'image', 'inspect', identifier], capture_output=True, timeout=20)
        if result.returncode or len(result.stdout) > 1024**2:
            raise ValueError('无法核验构建镜像。')
        rows = json.loads(result.stdout)
        if not isinstance(rows, list) or len(rows) != 1:
            raise ValueError('镜像核验响应无效。')
        verify_image(rows[0], identifier, labels)
        context.revalidate()
        return {'schema_version': 1, 'image_id': identifier, 'platform': 'linux/amd64',
                'source_digest': context.bundle.release.digest, 'bundle_digest': context.bundle.digest,
                'recipe_digest': context.recipe_digest, 'version': context.bundle.release.version,
                'python_base': context.bundle.images['python'], 'postgres_base': context.bundle.images['postgres']}
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as error:
        raise ValueError('运行镜像构建或核验不可用。') from error
    finally:
        if iid.is_file() and not iid.is_symlink():
            iid.unlink()
