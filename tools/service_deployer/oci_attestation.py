"""Bound, non-runnable BuildKit in-toto metadata; never execute or fetch it."""

MANIFEST = 'application/vnd.oci.image.manifest.v1+json'
CONFIG = 'application/vnd.oci.image.config.v1+json'
STATEMENT = 'application/vnd.in-toto+json'


def verify_attestation(row, target_digest, archive, files, read_json, descriptor):
    annotations = {'vnd.docker.reference.type': 'attestation-manifest', 'vnd.docker.reference.digest': target_digest}
    if row.get('platform') != {'architecture': 'unknown', 'os': 'unknown'}:
        raise ValueError('来源证明不得声明为可运行平台。')
    name = descriptor(row, {MANIFEST}, annotations=annotations, platform={'os': 'unknown', 'architecture': 'unknown'})
    manifest = read_json(archive, files[name])
    if (not isinstance(manifest, dict) or set(manifest) != {'schemaVersion', 'mediaType', 'config', 'layers'}
            or type(manifest['schemaVersion']) is not int or manifest['schemaVersion'] != 2
            or manifest['mediaType'] != MANIFEST or not isinstance(manifest['layers'], list)
            or not 1 <= len(manifest['layers']) <= 16):
        raise ValueError('来源证明清单无效。')
    config = read_json(archive, files[descriptor(manifest['config'], {CONFIG})])
    layer_ids, total = [], 0
    for layer in manifest['layers']:
        if not isinstance(layer, dict) or type(layer.get('size')) is not int or layer['size'] > 256 * 1024:
            raise ValueError('来源证明元数据超过限额。')
        total += layer['size']
        if total > 1024**2:
            raise ValueError('来源证明元数据总量超过限额。')
        annotation = layer.get('annotations')
        if (not isinstance(annotation, dict) or set(annotation) != {'in-toto.io/predicate-type'}
                or not isinstance(annotation['in-toto.io/predicate-type'], str)
                or not 1 <= len(annotation['in-toto.io/predicate-type']) <= 512):
            raise ValueError('来源证明类型声明无效。')
        name = descriptor(layer, {STATEMENT}, annotations=annotation)
        statement = read_json(archive, files[name])
        if (not isinstance(statement, dict) or set(statement) != {'_type', 'predicateType', 'subject', 'predicate'}
                or statement['_type'] not in ('https://in-toto.io/Statement/v0.1', 'https://in-toto.io/Statement/v1')
                or statement['predicateType'] != annotation['in-toto.io/predicate-type']
                or not isinstance(statement['predicate'], dict) or not isinstance(statement['subject'], list)
                or len(statement['subject']) > 16):
            raise ValueError('来源证明内容与类型声明不一致。')
        for subject in statement['subject']:
            if (not isinstance(subject, dict) or set(subject) != {'name', 'digest'}
                    or not isinstance(subject['name'], str)
                    or subject['digest'] != {'sha256': target_digest.split(':')[1]}):
                raise ValueError('来源证明指向了其他镜像。')
        layer_ids.append(layer['digest'])
    # This is BuildKit's legacy attestation-image format, not executable code.
    # artifactType/subject/embedded-data OCI variants require their own gate.
    if config != {'architecture': 'unknown', 'os': 'unknown', 'config': {},
                  'rootfs': {'type': 'layers', 'diff_ids': layer_ids}}:
        raise ValueError('来源证明配置含未批准的运行字段。')
