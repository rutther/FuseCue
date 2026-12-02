"""Read-only, owner-bound storage observations for finished capacity history.

Original claims and plans are never updated. Active reservations keep the
ordinary strict mount comparison; only completed claims can use a separately
authenticated historical/live binding (or the private non-authorizing census).
"""
import hashlib
import json

from .capacity import CapacityError,PHASES
from .storage_reattachment_state import historical_identity_matches


def observe_capacity(coordinator,claim,registry,*,owner_id,contract_hash,budget):
    ledger=coordinator.capacity
    with ledger._read() as db:
        ledger._metadata(db)
        row=db.execute('SELECT * FROM capacity_claim WHERE operation_id=?',[claim['operation_id']]).fetchone()
    if row is None or dict(row)!=claim:
        raise CapacityError('历史容量核验不能替换原账本的身份或完成状态。')
    plan=json.loads(claim['plan'])
    if (hashlib.sha256(claim['plan'].encode()).hexdigest()!=claim['fingerprint']
            or claim['instance_id']!=registry.target_instance or owner_id!=claim['operation_id']
            or set(plan)!={'instance_id','roots','phases'}):
        raise CapacityError('历史容量来源或物理计划无法认证。')
    actual=ledger._plan(registry,budget)
    if (actual['instance_id']!=plan['instance_id'] or actual['phases']!=plan['phases']
            or set(actual['roots'])!=set(plan['roots'])):
        raise CapacityError('历史容量预算、目标范围或实例变化。')
    if actual!=plan:
        if (claim['state'],claim['cursor'])!=('finished',len(PHASES)):
            raise CapacityError('活动容量不能借用历史存储接续。')
        for target,old in plan['roots'].items():
            current=actual['roots'][target]
            if (old.get('path')!=current['path'] or not historical_identity_matches(coordinator,
                    owner_kind='upgrade',owner_id=owner_id,contract_hash=contract_hash,role='capacity',
                    target=target,path=current['path'],deployment_id=registry.target_instance,
                    historical={k:old[k] for k in ('device','inode','mount_id')},
                    actual={k:current[k] for k in ('device','inode','mount_id')})):
                raise CapacityError('已完成容量的历史磁盘尚未完成认证接续。')
    # This remains a strict fresh comparison to REAL observations, including
    # read-only/writability checks and changes during the current inspection.
    return ledger._samples(actual,registry)
