"""Full restore-envelope reservation in the original host-wide capacity ledger.

The database estimate must be privately measured/approved; dump compression is
not a bound on restored PG size. This ledger is not a filesystem quota.
"""
from dataclasses import dataclass, field
import hmac

from .backup_requests import _encoded
from .capacity import CapacityError, PHASES
from .storage import StorageRegistry

MB = 1024**2


def validate_restore_budget(policy, max_bytes):
    fields = {'database_peak_bytes', 'temporary_peak_bytes', 'media_peak_bytes', 'basis'}
    if (not isinstance(policy, dict) or set(policy) != fields
            or not isinstance(policy['basis'], str) or not 16 <= len(policy['basis']) <= 1000
            or type(max_bytes) is not int or not MB <= max_bytes <= 1024**4
            or any(type(policy[key]) is not int or not 0 < policy[key] <= 1024**5 for key in fields - {'basis'})
            or policy['database_peak_bytes'] < 256 * MB or policy['media_peak_bytes'] < max_bytes
            or policy['temporary_peak_bytes'] < 4 * max_bytes + 64 * MB):
        raise CapacityError('恢复需要明确的数据库实测峰值、媒体/认证临时峰值及预算依据。')
    return dict(policy)


@dataclass
class RestoreHold:
    context: object = field(repr=False)
    ledger: object = field(repr=False)
    registry: object = field(repr=False)
    grant: object = field(repr=False)

    def check(self):
        self.context.current()
        self.ledger.check(self.grant, self.registry)

    def complete(self):
        self.context.current()
        self.ledger.complete(self.grant, self.registry)


class RestoreCapacity:
    def __init__(self, coordinator, max_bytes, policy):
        if coordinator.capacity is None:
            raise CapacityError('恢复需要同主机共享容量账本。')
        self.coordinator, self.ledger = coordinator, coordinator.capacity
        self.max_bytes, self.policy = max_bytes, validate_restore_budget(policy, max_bytes)

    def _parts(self, context):
        context.current()
        if context.coordinator is not self.coordinator:
            raise CapacityError('恢复容量不属于原控制实例。')
        roots = {key: row['path'] for key, row in context.target['roots'].items()}
        registry = StorageRegistry(context.target['deployment_id'], {
            **roots, 'journal': self.coordinator.store.root, 'ledger': self.ledger.root})
        for role, expected in context.target['roots'].items():
            sample = registry.discover(role)
            if expected != {key: getattr(sample, key) for key in expected}:
                raise CapacityError('恢复预留前批准目录或挂载已变化，未接管新目录。')
        peak = {'database': {'bytes': self.policy['database_peak_bytes'], 'inodes': 4096},
                'media': {'bytes': self.policy['media_peak_bytes'], 'inodes': 100128},
                'temporary': {'bytes': self.policy['temporary_peak_bytes'], 'inodes': 200128},
                'control': {'bytes': 16 * MB, 'inodes': 256}, 'journal': {'bytes': 8 * MB, 'inodes': 128},
                'ledger': {'bytes': 8 * MB, 'inodes': 128}}
        budget = {phase: peak if phase == 'provision' else {} for phase in PHASES}
        token = hmac.digest(self.coordinator.key, b'restore-capacity-v1\0' + _encoded({
            'id': context.request_id, 'epoch': context.epoch, 'claim': context.claim_hash}), 'sha256').hex()
        return registry,budget,token

    def reserve(self, context):
        registry,budget,token=self._parts(context)
        grant = self.ledger.reserve(registry, context.request_id, context.epoch, token, budget)
        hold = RestoreHold(context, self.ledger, registry, grant); hold.check()
        return hold

    def complete_verified(self,context,expected_epoch):
        registry,budget,_=self._parts(context)
        self.ledger.complete_verified(registry,context.request_id,expected_epoch,budget,check_current=context.current)
