"""Verify a complete single-platform OCI archive graph without extraction.

This deployment format permits untagged runtime images, not arbitrary OCI
artifacts. External descriptors, extra roots and ambiguous Docker fallbacks
are refused. Both containerd manifest IDs and classic config IDs are bound.
"""
import gzip
import hashlib
import re
from .image_contract import verify_image
from .oci_attestation import verify_attestation

INDEX = 'application/vnd.oci.image.index.v1+json'
MANIFEST = 'application/vnd.oci.image.manifest.v1+json'
CONFIG = 'application/vnd.oci.image.config.v1+json'
TAR = 'application/vnd.oci.image.layer.v1.tar'
GZIP = TAR + '+gzip'
MAX_UNPACKED = 4 * 1024**3


def verify_oci(archive, files, value, read_json):
    if not {'index.json', 'oci-layout'} <= set(files):
        raise ValueError('OCI归档缺少完整布局。')
    if read_json(archive, files['oci-layout']) != {'imageLayoutVersion': '1.0.0'}:
        raise ValueError('OCI布局版本无效。')
    reached, identities = {'index.json', 'oci-layout'}, set()

    def descriptor(row, kinds, *, annotations=None, platform=None):
        allowed = {'mediaType', 'digest', 'size', 'platform'} | ({'annotations'} if annotations is not None else set())
        if (not isinstance(row, dict) or set(row) - allowed
                or not {'mediaType', 'digest', 'size'} <= set(row) or row['mediaType'] not in kinds
                or not isinstance(row['digest'], str) or not re.fullmatch('sha256:[a-f0-9]{64}', row['digest'])
                or type(row['size']) is not int or row['size'] <= 0):
            raise ValueError('OCI描述符含外部引用、标签或无效字段。')
        if annotations is not None and row.get('annotations') != annotations:
            raise ValueError('OCI描述符元数据声明不匹配。')
        if 'platform' in row and row['platform'] != (platform or {'os': 'linux', 'architecture': 'amd64'}):
            raise ValueError('OCI描述符平台不匹配。')
        name = 'blobs/sha256/' + row['digest'].split(':')[1]
        if name not in files or files[name].size != row['size']:
            raise ValueError('OCI描述符大小或内容缺失。')
        digest = hashlib.sha256()
        with archive.extractfile(files[name]) as stream:
            for body in iter(lambda: stream.read(1024**2), b''):
                digest.update(body)
        if 'sha256:' + digest.hexdigest() != row['digest']:
            raise ValueError('OCI内容摘要不匹配。')
        reached.add(name)
        return name

    def image_index(row, depth):
        if (depth > 4 or not isinstance(row, dict) or set(row) != {'schemaVersion', 'mediaType', 'manifests'}
                or type(row['schemaVersion']) is not int or row['schemaVersion'] != 2 or row['mediaType'] != INDEX
                or not isinstance(row['manifests'], list) or not 1 <= len(row['manifests']) <= 9
                or any(not isinstance(item, dict) for item in row['manifests'])):
            raise ValueError('OCI运行归档必须只含一个无标签的平台镜像。')
        runnable = [item for item in row['manifests'] if 'annotations' not in item]
        proofs = [item for item in row['manifests'] if 'annotations' in item]
        if len(runnable) != 1:
            raise ValueError('OCI运行归档不能包含第二个可运行镜像。')
        item = runnable[0]
        name = descriptor(item, {INDEX, MANIFEST})
        identities.add(item['digest'])
        child = read_json(archive, files[name])
        if item['mediaType'] == INDEX:
            manifest, target_digest = image_index(child, depth + 1)
        else:
            manifest, target_digest = child, item['digest']
        for proof in proofs:
            verify_attestation(proof, target_digest, archive, files, read_json, descriptor)
        return manifest, target_digest

    manifest, _ = image_index(read_json(archive, files['index.json']), 0)
    if (not isinstance(manifest, dict) or set(manifest) != {'schemaVersion', 'mediaType', 'config', 'layers'}
            or type(manifest['schemaVersion']) is not int or manifest['schemaVersion'] != 2
            or manifest['mediaType'] != MANIFEST or not isinstance(manifest['layers'], list)
            or not 1 <= len(manifest['layers']) <= 128):
        raise ValueError('OCI镜像清单无效。')
    config_name = descriptor(manifest['config'], {CONFIG})
    identities.add(manifest['config']['digest'])
    if value['image_id'] not in identities:
        raise ValueError('OCI运行身份不属于已验证的唯一镜像。')
    config = read_json(archive, files[config_name])
    if not isinstance(config, dict):
        raise ValueError('OCI镜像配置无效。')
    labels = {f'siteos.conversations.{key}': value[key + '_digest'] for key in ('source', 'bundle', 'recipe')}
    verify_image({'Id': value['image_id'], 'Os': config.get('os'), 'Architecture': config.get('architecture'),
                  'Config': config.get('config')}, value['image_id'], labels)
    rootfs = config.get('rootfs', {})
    if (not isinstance(rootfs, dict) or rootfs.get('type') != 'layers'
            or not isinstance(rootfs.get('diff_ids'), list) or len(rootfs['diff_ids']) != len(manifest['layers'])):
        raise ValueError('OCI根文件系统合同无效。')
    layer_names, unpacked = [], 0
    for row, expected in zip(manifest['layers'], rootfs['diff_ids']):
        name = descriptor(row, {TAR, GZIP})
        layer_names.append(name)
        digest = hashlib.sha256()
        with archive.extractfile(files[name]) as source:
            stream = gzip.GzipFile(fileobj=source) if row['mediaType'] == GZIP else source
            try:
                for body in iter(lambda: stream.read(1024**2), b''):
                    unpacked += len(body)
                    if unpacked > MAX_UNPACKED:
                        raise ValueError('OCI镜像层解压超出批准限额。')
                    digest.update(body)
            except (OSError, EOFError):
                raise ValueError('OCI压缩镜像层不完整。') from None
            finally:
                if stream is not source:
                    stream.close()
        if expected != 'sha256:' + digest.hexdigest():
            raise ValueError('OCI镜像层与根文件系统摘要不匹配。')
    # Docker 29 emits a compatibility manifest as well as the OCI graph. A
    # second interpretation must reference exactly the same untagged image.
    if 'manifest.json' in files:
        compatible = read_json(archive, files['manifest.json'])
        expected = {'Config': config_name, 'Layers': layer_names}
        if (not isinstance(compatible, list) or len(compatible) != 1 or not isinstance(compatible[0], dict)
                or set(compatible[0]) - {'Config', 'Layers', 'RepoTags'}
                or compatible[0].get('RepoTags') not in (None, [])
                or any(compatible[0].get(key) != data for key, data in expected.items())):
            raise ValueError('Docker兼容清单与OCI唯一镜像不一致。')
        reached.add('manifest.json')
    if set(files) != reached:
        raise ValueError('OCI归档包含未验证的额外内容。')
