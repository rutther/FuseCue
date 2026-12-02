"""Backup peak admission through the original host-wide installation ledger.

This is a conservative future-write reservation, not a filesystem quota.
Failed/unknown jobs keep the full peak. Only a verified original worker may
complete its hold; timeouts and process exits never free another job's space.
"""
from dataclasses import dataclass,field
import hashlib
import hmac
import json
from .capacity import CapacityError,PHASES
from .storage import StorageRegistry

MB=1024**2


@dataclass
class BackupHold:
    owner:object=field(repr=False)
    grant:object=field(repr=False)
    registry:object=field(repr=False)
    claim_hash:str=field(repr=False)

    def _current(self):
        row=self.owner._claim(self.grant.operation_id)
        if row['epoch']!=self.grant.epoch or not hmac.compare_digest(row['token_hash'],self.claim_hash):
            raise CapacityError('原备份执行身份已失效，不能修改或释放容量。')

    def check(self):
        self._current()
        self.owner.ledger.check(self.grant,self.registry)

    def complete(self):
        self._current()
        self.owner.ledger.complete(self.grant,self.registry)


class BackupCapacity:
    def __init__(self,coordinator,max_bytes):
        if coordinator.capacity is None or type(max_bytes) is not int or not MB<=max_bytes<=1024**4:
            raise CapacityError('备份需要已配置的同主机共享容量账本和明确容量上限。')
        self.coordinator,self.ledger,self.max_bytes=coordinator,coordinator.capacity,max_bytes

    def binding(self):
        return {'root':str(self.ledger.root),'host_id':self.ledger.host_id,
                'headroom_bytes':self.ledger.headroom_bytes,'policy':'backup-peak-v1'}

    def _claim(self,identity):
        with self.coordinator.store._write() as db:
            row=db.execute('SELECT id,kind,state,epoch,token_hash FROM maintenance_operation WHERE id=?',[identity]).fetchone()
        if (row is None or row['kind']!='backup' or row['state']!='running'
                or type(row['epoch']) is not int or row['epoch']<1
                or not isinstance(row['token_hash'],str) or len(row['token_hash'])!=64):
            raise CapacityError('备份没有有效的持久执行身份，未预留或写入。')
        return dict(row)

    def reserve(self,operation,identity,permit):
        permit.check(self.coordinator.store)
        if operation['plan']['instance_id']!=self.coordinator.storage.target_instance:
            raise CapacityError('备份容量目标与原安装实例不同。')
        claim=self._claim(identity)
        selected=operation['plan']['storage']
        registry=StorageRegistry(self.coordinator.storage.target_instance,{
            'backup':self.coordinator.storage.roots[selected['backup']],
            'temporary':self.coordinator.storage.roots[selected['temporary']],
            'control':self.coordinator.store.root,'ledger':self.ledger.root})
        # Same device aliases pool together in CapacityLedger._remaining.
        # 100000 archived members may each get a verified extracted copy.
        peak={'backup':{'bytes':4*self.max_bytes+64*MB,'inodes':200032},
              'temporary':{'bytes':self.max_bytes+64*MB,'inodes':128},
              'control':{'bytes':8*MB,'inodes':128},'ledger':{'bytes':8*MB,'inodes':128}}
        budget={phase:peak if phase=='provision' else {} for phase in PHASES}
        body=json.dumps({'id':identity,'epoch':claim['epoch'],'claim':claim['token_hash']},sort_keys=True).encode()
        token=hmac.digest(self.coordinator.key,b'backup-capacity-claim-v1\0'+body,'sha256').hex()
        grant=self.ledger.reserve(registry,identity,claim['epoch'],token,budget)
        hold=BackupHold(self,grant,registry,claim['token_hash'])
        hold.check()
        return hold
