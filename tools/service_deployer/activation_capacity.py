"""Bounded metadata-only activation envelope in the existing shared ledger.

Separate activation UUID keeps the historical restore capacity receipt intact.
No archive extraction or user payload is performed by this fixed command.
"""
import hmac

from .backup_requests import _encoded
from .capacity import CapacityError, PHASES
from .restore_capacity import RestoreHold
from .storage import StorageRegistry


def _parts(coordinator,target):
    ledger=coordinator.capacity
    if ledger is None:raise CapacityError('本地启用需要原共享容量账本。')
    registry=StorageRegistry(target['deployment_id'],{
        **{name:sample['path'] for name,sample in target['roots'].items()},
        'journal':coordinator.store.root,'ledger':ledger.root})
    for name,expected in target['roots'].items():
        sample=registry.discover(name)
        if expected!={key:getattr(sample,key) for key in expected}:
            raise CapacityError('原启用目标目录或挂载已变化。')
    # One frozen-volume row plus bounded <=32MiB SQLite journal and fixed
    # private env/receipt files. No attachments/backup extraction are copied.
    mb=1024**2
    peak={'database':{'bytes':64*mb,'inodes':4096},'temporary':{'bytes':64*mb,'inodes':256},
          'control':{'bytes':8*mb,'inodes':128},'journal':{'bytes':8*mb,'inodes':128},
          'ledger':{'bytes':8*mb,'inodes':128}}
    budget={phase:peak if phase=='provision' else {} for phase in PHASES}
    return registry,budget


def reserve_activation(coordinator, row, target, execution):
    execution.check()
    registry,budget=_parts(coordinator,target)
    ledger=coordinator.capacity
    token=hmac.digest(coordinator.key,b'activation-capacity-v1\0'+_encoded({
        'id':row['id'],'epoch':row['epoch'],'input_hash':row['input_hash']}),'sha256').hex()
    grant=ledger.reserve(registry,row['id'],row['epoch'],token,budget)
    hold=RestoreHold(execution,ledger,registry,grant);hold.check()
    return hold


def complete_verified_activation(coordinator,row,target,execution_epoch,*,check_current):
    check_current();registry,budget=_parts(coordinator,target)
    coordinator.capacity.complete_verified(registry,row['id'],execution_epoch,budget,check_current=check_current)
