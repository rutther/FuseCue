"""Validated restore provenance, not source authentication or target approval.

The restore controller must resolve a successful backup and a private approved
empty target before constructing this binding. Resource names use deployment_id;
the archive, service health and business database retain their original identity.
"""
from dataclasses import asdict, dataclass
import hashlib
import json
import re
import uuid


def _instance(value):
    return isinstance(value, str) and re.fullmatch('[A-Za-z0-9._-]{1,100}', value) is not None


def _uuid(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


@dataclass(frozen=True)
class RestoreBinding:
    business_instance_id: str
    origin_installation_id: str
    source_backup_id: str
    restore_request_id: str
    source_deployment_id: str
    deployment_id: str
    release_digest: str
    archive_sha256: str

    def __post_init__(self):
        if (not all(_instance(value) for value in (
                self.business_instance_id, self.source_deployment_id, self.deployment_id))
                or self.deployment_id in (self.business_instance_id, self.source_deployment_id)
                or not all(_uuid(value) for value in (
                    self.origin_installation_id, self.source_backup_id, self.restore_request_id))
                or not all(isinstance(value, str) and re.fullmatch('[a-f0-9]{64}', value)
                           for value in (self.release_digest, self.archive_sha256))):
            raise ValueError('恢复来源、原业务或独立目标部署关联无效。')

    def digest(self):
        document = json.dumps(asdict(self), sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        return hashlib.sha256(b'conversations-restore-binding-v1\0' + document).hexdigest()
