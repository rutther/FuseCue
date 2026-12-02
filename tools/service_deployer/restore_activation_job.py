"""Fixed local-write activation, separate from restore and channel cutover.

Reuse the restore job's owned-container, persist-before-start and inspection
engine. This contract cannot replay an archive or reopen a channel. A trusted
activation coordinator must validate current data and journal the request/CID
before exposing the action; this class is not a public RPC operation.
"""
import hashlib
import math
from pathlib import Path
import re

from .backup_requests import _identity
from .docker_service import DockerService
from .release import PG_BACKUP_CLIENT_CAPABILITY, RESTORE_LOCAL_ACTIVATION_CAPABILITY
from .restore_job import RestoreJob


class RestoreActivationJob(RestoreJob):
    def __init__(self, service, request_id, contract_hash, *, data, operation_id, expected_epoch):
        if (not isinstance(service, DockerService) or service.image_contract is None
                or PG_BACKUP_CLIENT_CAPABILITY not in service.release.capabilities
                or RESTORE_LOCAL_ACTIVATION_CAPABILITY not in service.release.capabilities
                or not isinstance(contract_hash, str) or not re.fullmatch('[a-f0-9]{64}', contract_hash)
                or type(expected_epoch) is not int or not 1 <= expected_epoch < 2**63 - 1):
            raise ValueError('本地启用要求明确的发行能力、原任务合同和包内执行代次。')
        self.request_id = _identity(request_id)
        self.operation_id = _identity(operation_id)
        self.expected_epoch = expected_epoch
        self.service, self.runner = service, service.runner
        self.action = 'activate_local'
        self.name = 'siteos-cv-job-' + hashlib.sha256((self.request_id + ':' + self.action).encode()).hexdigest()[:24]
        self.labels = {**service.labels, 'siteos.conversations.restore-request': self.request_id,
                       'siteos.conversations.restore-contract': contract_hash,
                       'siteos.conversations.restore-stage': self.action}
        self.environment = None
        self.data = Path(data)
        if not self.data.is_absolute() or any(char in str(self.data) for char in ',\0\r\n'):
            raise ValueError('本地启用只接受已批准的原恢复维护目录。')
        self.data_identity = self._data_identity()
        self.command = ['service_backup', 'enable-local-writes', '--root', '/var/lib/conversations/recovery',
                        '--operation-id', self.operation_id, '--expected-epoch', str(self.expected_epoch)]

    def extra_mounts(self):
        return [(self.data, '/var/lib/conversations/recovery', True)]

    def _storage_check(self):
        if self._data_identity() != self.data_identity:
            raise ValueError('原恢复维护目录已被替换，未启用本地写入。')

    def receipt(self, value):
        if (not isinstance(value, dict) or set(value) != {'id', 'kind', 'state', 'phase', 'epoch', 'updated_at'}
                or value['id'] != self.operation_id or value['kind'] != 'restore'
                or value['state'] != 'succeeded' or value['phase'] != 'complete'
                or type(value['epoch']) is not int or value['epoch'] != self.expected_epoch + 1
                or type(value['updated_at']) not in (int, float) or not math.isfinite(value['updated_at'])):
            raise ValueError('本地启用子任务未返回原维护任务的精确完成回执。')
        return value
