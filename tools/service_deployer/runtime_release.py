"""Signed, untagged Docker/OCI runtime verification/import; stdlib only."""
from dataclasses import dataclass
from typing import ClassVar
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile
from .control_files import checked_file
from .image_contract import verify_image
from .oci_layout import verify_oci
from .signatures import canonical, verify_openssl

DOMAIN = b'SiteOS.Conversations.Runtime.v1\0'
MAX_ARCHIVE = 2 * 1024**3
_LAYOUT_PROOF_MARKER = object()
FIELDS = {'schema_version', 'id', 'version', 'platform', 'image_id', 'source_digest',
          'bundle_digest', 'recipe_digest', 'archive_sha256', 'archive_bytes'}


def _hash_file(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for body in iter(lambda: stream.read(1024**2), b''):
            h.update(body)
    return h.hexdigest()


def _fields(value):
    if (not isinstance(value, dict) or set(value) != FIELDS or type(value['schema_version']) is not int
            or value['schema_version'] != 1 or value['id'] != 'siteos.conversations-runtime'
            or value['platform'] != 'linux/amd64' or not isinstance(value['version'], str)
            or not re.fullmatch(r'\d+\.\d+\.\d+', value['version'])
            or not isinstance(value['image_id'], str) or not re.fullmatch('sha256:[a-f0-9]{64}', value['image_id'])
            or any(not isinstance(value[key], str) or not re.fullmatch('[a-f0-9]{64}', value[key])
                   for key in ('source_digest', 'bundle_digest', 'recipe_digest', 'archive_sha256'))
            or type(value['archive_bytes']) is not int or not 1024 <= value['archive_bytes'] <= MAX_ARCHIVE):
        raise ValueError('运行发行清单无效。')


def runtime_document(archive, *, image_id, version, source_digest, bundle_digest, recipe_digest):
    archive, info = checked_file(archive, trusted=True, limit=MAX_ARCHIVE)
    value = {'schema_version': 1, 'id': 'siteos.conversations-runtime', 'version': version,
        'platform': 'linux/amd64', 'image_id': image_id, 'source_digest': source_digest,
        'bundle_digest': bundle_digest, 'recipe_digest': recipe_digest,
        'archive_bytes': info.st_size, 'archive_sha256': _hash_file(archive)}
    _fields(value)
    return canonical(value)


def _safe_name(name):
    if (not isinstance(name, str) or not 1 <= len(name) <= 240 or name.startswith('/') or '\\' in name or ':' in name
            or str(PurePosixPath(name)) != name or any(part in ('.', '..') or not re.fullmatch('[A-Za-z0-9_.-]+', part) for part in name.split('/'))):
        raise ValueError('运行镜像归档路径无效。')
    return name


def _json(archive, member):
    if member.size > 256 * 1024:
        raise ValueError('镜像元数据过大。')
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('镜像元数据字段重复。')
            result[key] = value
        return result
    return json.loads(archive.extractfile(member).read(), object_pairs_hook=unique)


def _layout(path, value):
    try:
        with tarfile.open(path, mode='r:') as archive:
            files, names, total = {}, set(), 0
            for member in archive:
                name = _safe_name(member.name.rstrip('/') if member.isdir() else member.name)
                if name.casefold() in names or len(names) >= 4096:
                    raise ValueError('镜像条目重复或过多。')
                names.add(name.casefold())
                if member.isdir():
                    continue
                if not member.isfile() or member.size < 0:
                    raise ValueError('镜像外层不能包含链接或特殊文件。')
                total += member.size
                if total > value['archive_bytes']:
                    raise ValueError('镜像展开大小不匹配。')
                files[name] = member
            if {'index.json', 'oci-layout'} & set(files):
                verify_oci(archive, files, value, _json)
                return
            if 'manifest.json' not in files:
                raise ValueError('当前仅支持完整验证的单镜像Docker归档。')
            manifest = _json(archive, files['manifest.json'])
            if not isinstance(manifest, list) or len(manifest) != 1 or not isinstance(manifest[0], dict):
                raise ValueError('运行归档必须只包含一个镜像。')
            row = manifest[0]
            if set(row) - {'Config', 'Layers', 'RepoTags', 'LayerSources'} or not {'Config', 'Layers'} <= set(row) or row.get('RepoTags') not in (None, []):
                raise ValueError('运行归档不能覆盖镜像标签。')
            config_name, layers = _safe_name(row['Config']), row['Layers']
            if (config_name not in files or not isinstance(layers, list) or not 1 <= len(layers) <= 128
                    or any(not isinstance(layer, str) or _safe_name(layer) not in files for layer in layers)
                    or len(set(layers)) != len(layers)):
                raise ValueError('镜像层合同无效。')
            config = _json(archive, files[config_name])
            config_body = archive.extractfile(files[config_name]).read()
            if 'sha256:' + hashlib.sha256(config_body).hexdigest() != value['image_id']:
                raise ValueError('镜像配置ID不匹配。')
            labels = {'siteos.conversations.source': value['source_digest'], 'siteos.conversations.bundle': value['bundle_digest'],
                      'siteos.conversations.recipe': value['recipe_digest']}
            verify_image({'Id': value['image_id'], 'Os': config.get('os'), 'Architecture': config.get('architecture'),
                          'Config': config.get('config')}, value['image_id'], labels)
            rootfs = config.get('rootfs', {})
            if rootfs.get('type') != 'layers' or not isinstance(rootfs.get('diff_ids'), list) or len(rootfs['diff_ids']) != len(layers):
                raise ValueError('镜像根文件系统合同无效。')
            for layer, expected in zip(layers, rootfs['diff_ids']):
                h = hashlib.sha256()
                with archive.extractfile(files[layer]) as stream:
                    for body in iter(lambda: stream.read(1024**2), b''):
                        h.update(body)
                if expected != 'sha256:' + h.hexdigest():
                    raise ValueError('镜像层摘要不匹配或压缩格式未支持。')
            permitted = {'manifest.json', 'repositories', config_name, *layers}
            for layer in layers:
                parent = PurePosixPath(layer).parent
                permitted.update(str(parent / name) for name in ('json', 'VERSION'))
            if set(files) - permitted or ('repositories' in files and _json(archive, files['repositories']) != {}):
                raise ValueError('镜像归档包含未批准的元数据。')
    except (tarfile.TarError, KeyError, TypeError, AttributeError, json.JSONDecodeError, UnicodeError):
        raise ValueError('运行镜像归档无法完整验证。') from None


@dataclass(frozen=True)
class RuntimeRelease:
    archive: Path
    document: bytes
    digest: str
    image_id: str
    version: str
    source_digest: str
    bundle_digest: str
    recipe_digest: str
    archive_bytes: int
    archive_sha256: str
    # Process-local proof, deliberately absent from constructor/serialization.
    # A dataclasses.replace() copy starts without the original proof.
    _layout_proof: ClassVar[tuple|None] = None

    @property
    def labels(self):
        return {'siteos.conversations.source': self.source_digest, 'siteos.conversations.bundle': self.bundle_digest,
                'siteos.conversations.recipe': self.recipe_digest}

    def revalidate(self):
        if not isinstance(self.document,bytes) or len(self.document)>8192:
            raise ValueError('运行对象缺少有界原清单。')
        try:
            value=json.loads(self.document);_fields(value)
            if (canonical(value)!=self.document or hashlib.sha256(self.document).hexdigest()!=self.digest
                    or any(getattr(self,key)!=value[key] for key in ('image_id','version','source_digest',
                        'bundle_digest','recipe_digest','archive_bytes','archive_sha256'))):
                raise ValueError('运行对象与其原规范清单不一致。')
        except (TypeError,KeyError,UnicodeError):
            raise ValueError('运行对象缺少准确原清单。') from None
        path, info = checked_file(self.archive, trusted=True, limit=MAX_ARCHIVE)
        if info.st_size != self.archive_bytes or _hash_file(path) != self.archive_sha256:
            raise ValueError('已验证的运行镜像归档发生变化。')
        proof=(_LAYOUT_PROOF_MARKER,self.digest,self.archive_sha256)
        if self._layout_proof!=proof:
            _layout(path,value)
        _,after=checked_file(path,trusted=True,limit=MAX_ARCHIVE)
        keys=('st_dev','st_ino','st_mode','st_uid','st_gid','st_nlink','st_size','st_mtime_ns','st_ctime_ns')
        if tuple(getattr(info,key) for key in keys)!=tuple(getattr(after,key) for key in keys):
            raise ValueError('运行镜像归档在核验期间发生变化。')
        # The complete archive is ALWAYS hashed above. Identical cryptographic
        # content and canonical metadata imply the same already-checked layout;
        # neither timestamp equality nor a persisted/global cache grants trust.
        object.__setattr__(self,'_layout_proof',proof)


def verify_runtime(archive, document, signature, publisher_key, *, verifier=verify_openssl):
    if not isinstance(document, bytes) or len(document) > 8192 or not isinstance(signature, bytes) or len(signature) != 64 or not isinstance(publisher_key, bytes) or len(publisher_key) != 32:
        raise ValueError('运行发行签名材料无效。')
    try:
        verifier(DOMAIN + document, signature, publisher_key)
    except Exception:
        raise ValueError('运行发行物发布者签名无效或验证器不可用。') from None
    try:
        value = json.loads(document)
        _fields(value)
        if canonical(value) != document:
            raise ValueError('运行发行清单不是规范编码。')
        result = RuntimeRelease(Path(archive), document, hashlib.sha256(document).hexdigest(),
            **{key: value[key] for key in ('image_id', 'version', 'source_digest', 'bundle_digest', 'recipe_digest', 'archive_bytes', 'archive_sha256')})
        result.revalidate()
        return result
    except (json.JSONDecodeError, UnicodeError):
        raise ValueError('运行发行物清单无效。') from None


def import_runtime(release, *, runner=subprocess.run, docker_prefix=('docker',)):
    release.revalidate()  # Requires a private/trusted deployment-owned archive.
    def inspect():
        result = runner([*docker_prefix, 'image', 'inspect', release.image_id], capture_output=True, timeout=20)
        if result.returncode:
            if b'no such image' in result.stderr.lower() or b'no such object' in result.stderr.lower():
                return None
            raise ValueError('无法核验本机Docker镜像状态。')
        if len(result.stdout) > 1024**2:
            raise ValueError('Docker镜像状态过大。')
        rows = json.loads(result.stdout)
        if not isinstance(rows, list) or len(rows) != 1:
            raise ValueError('Docker镜像状态无效。')
        return verify_image(rows[0], release.image_id, release.labels)
    try:
        if inspect() is not None:
            return {'status': 'already_present', 'image_id': release.image_id}
        result = runner([*docker_prefix, 'image', 'load', '--input', str(release.archive)], capture_output=True, timeout=300)
        if result.returncode or inspect() is None:
            raise ValueError('运行镜像导入未通过真实核验。')
        return {'status': 'imported', 'image_id': release.image_id}
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        raise ValueError('运行镜像导入或核验不可用。') from None
