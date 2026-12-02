"""Upgrade/backup future-write peak on the existing host-wide capacity ledger.

The trusted deployment resolver supplies an approved current storage registry;
this module is admission, not storage authorization or a filesystem quota.
Unknown work retains its grant. Neither elapsed time nor an interrupted worker
is authority to free it. Successful publication may complete its own grant.
"""
from dataclasses import dataclass,field
import hashlib
import hmac
import sqlite3

from .application_upgrades import UpgradeExecution
from .backup_requests import _encoded
from .capacity import CapacityError,PHASES
from .storage import StorageRegistry

MB=1024**2


def _completion_boundary(queue,identity,capacity_hash,*,permit,actor,session):
    """Fresh cleanup scope/head/business gate without a Root writer."""
    permit.check(queue.store)
    db=sqlite3.connect(queue.store.path.as_uri()+'?mode=ro',uri=True,timeout=3);db.row_factory=sqlite3.Row
    try:
        db.execute('PRAGMA query_only=ON');db.execute('BEGIN')
        return queue._capacity_completion_ready(db,identity,capacity_hash,actor,session)
    finally:db.close()


def validate_upgrade_budget(value):
    fields={'max_backup_bytes','database_peak_bytes','temporary_peak_bytes','control_peak_bytes','basis'}
    if (not isinstance(value,dict) or set(value)!=fields
            or any(type(value[key]) is not int or not MB<=value[key]<=1024**4 for key in fields-{'basis'})
            or not isinstance(value['basis'],str) or not 1<=len(value['basis'].strip())<=500):
        raise CapacityError('升级需要明确的备份上限、数据库/临时/控制增量峰值和测算依据。')
    return dict(value)


@dataclass
class UpgradeCapacityHold:
    owner:object=field(repr=False)
    execution:object=field(repr=False)
    registry:object=field(repr=False)
    grant:object=field(repr=False)
    root_epoch:int
    claim_hash:str=field(repr=False)
    binding_hash:str

    def _current(self,*,finished=False):
        execution=self.execution;queue=execution.queue
        execution.permit.check(queue.store)
        row=queue._record(execution.row['id'])
        if (row['input_hash']!=execution.row['input_hash'] or row['epoch']!=execution.row['epoch']
                or row['root_epoch']!=self.root_epoch):
            raise CapacityError('原升级容量执行身份已失效。')
        if row['status']=='running':
            if not hmac.compare_digest(row['token_hash'] or '',self.claim_hash):
                raise CapacityError('旧升级worker不能操作新执行器的预留。')
            execution.check()
            return
        if finished and row['status']=='succeeded' and execution.published:
            result=queue._public(row)['result'];head=queue.versions.head(row['deployment_id'])
            if (head is not None and result['head_fingerprint']==head['fingerprint']
                    and head['version']['generation_id']==row['id']):
                from .application_versions import ApplicationVersion
                version=ApplicationVersion(**head['version'])
                with queue.store._write() as db:
                    queue._require_business_ready(db,row)
                    actor,session=execution.row['actor_hash'],execution.row['session_hash']
                    queue.authorize(db,version,actor,session,write=True)
                    if queue.authority is not None:
                        queue.authority.require_intent(db,version,actor,session,action='cleanup',
                            target_release=version.release_digest,original_id=row['id'])
                return
        raise CapacityError('原升级没有可核对的当前执行或已发布完成事实，预留保留。')

    def check(self):
        self._current();self.owner.ledger.check(self.grant,self.registry)

    def complete(self):
        self._current(finished=True)
        if not self.execution.published:
            raise CapacityError('升级尚未发布当前应用，不能提前释放完整峰值。')
        queue=self.execution.queue;row=queue._record(self.execution.row['id']);document=queue._capacity_document(row)
        if document is None or document['capacity_hash']!=self.binding_hash:
            raise CapacityError('原容量执行合同不同，未结束维护。')
        if self.owner.ledger._plan(self.registry,document['budget'])!=document['plan']:
            raise CapacityError('原容量目录或预算变化，未结束维护。')
        def boundary():
            _completion_boundary(queue,row['id'],self.binding_hash,permit=self.execution.permit,
                actor=self.execution.row['actor_hash'],session=self.execution.row['session_hash'])
        if self.owner.ledger.completed(row['id'],self.registry.target_instance,epoch=document['operation_epoch']):
            self.owner.ledger.complete_verified(self.registry,row['id'],document['operation_epoch'],document['budget'],
                check_current=boundary)
        else:self.owner.ledger.complete(self.grant,self.registry,check_current=boundary)
        queue._capacity_complete(row['id'],self.binding_hash,permit=self.execution.permit,
            actor_digest=self.execution.row['actor_hash'],session_digest=self.execution.row['session_hash'],source='original-worker')


class UpgradeCapacity:
    def __init__(self,coordinator,policy):
        if coordinator.capacity is None:
            raise CapacityError('升级需要原主机共享容量账本。')
        self.coordinator,self.ledger=coordinator,coordinator.capacity
        self.policy=validate_upgrade_budget(policy)

    def reserve(self,execution,registry):
        if (not isinstance(execution,UpgradeExecution) or execution.queue.coordinator is not self.coordinator
                or not isinstance(registry,StorageRegistry)):
            raise CapacityError('升级容量需要原持久执行器与可信存储解析。')
        current=execution.check();version=execution.original
        if (current['root_epoch'] is None or registry.target_instance!=version.deployment_id
                or set(registry.roots)!={'database','temporary','backup','control','ledger'}
                or registry.roots['control']!=self.coordinator.store.root or registry.roots['ledger']!=self.ledger.root):
            raise CapacityError('升级尚未claim或容量根不属于原物理部署。')
        p=self.policy;maximum=p['max_backup_bytes']
        peak={'backup':{'bytes':4*maximum+64*MB,'inodes':200032},
            'temporary':{'bytes':maximum+64*MB+p['temporary_peak_bytes'],'inodes':512},
            'database':{'bytes':p['database_peak_bytes'],'inodes':1024},
            'control':{'bytes':p['control_peak_bytes'],'inodes':128},
            'ledger':{'bytes':8*MB,'inodes':128}}
        budget={phase:peak if phase=='provision' else {} for phase in PHASES}
        plan=self.ledger._plan(registry,budget)
        fingerprint=hashlib.sha256(_encoded(plan)).hexdigest()
        binding=hmac.digest(self.coordinator.key,b'upgrade-capacity-v1\0'+_encoded({
            'input_hash':execution.row['input_hash'],'root_epoch':current['root_epoch'],
            'epoch':current['epoch'],'claim':current['token_hash'],'plan':fingerprint,'policy':p}),'sha256').hex()
        grant=self.ledger.reserve(registry,execution.row['id'],current['epoch'],binding,budget)
        # Only a non-reusable fingerprint enters the backup intent. The grant
        # capability stays in this private worker object, never in public data.
        fingerprint=hashlib.sha256(binding.encode()).hexdigest()
        hold=UpgradeCapacityHold(self,execution,registry,grant,current['root_epoch'],current['token_hash'],fingerprint)
        hold.check()
        execution.capacity_reserved(plan=plan,budget=budget,capacity_hash=fingerprint)
        return hold

    @staticmethod
    def finish_published(queue,request_id,registry,*,permit,actor_digest,session_digest,verify_current):
        """New authorized worker closes original published work, never re-upgrades.

        Uses the authenticated ORIGINAL budget, not the current policy or an
        expired worker token. This is private worker IO, not a new public RPC.
        Native/resource observation is supplied only by the trusted resolver.
        """
        from .application_upgrades import ApplicationUpgradeRequests
        from .application_versions import ApplicationVersion
        from .backup_requests import BackupRequests,_identity
        from .coordinator import OperationPermit
        if (not isinstance(queue,ApplicationUpgradeRequests) or not isinstance(registry,StorageRegistry)
                or not isinstance(permit,OperationPermit) or permit.coordinator is not queue.coordinator
                or not callable(verify_current) or queue.coordinator.capacity is None):
            raise CapacityError('原发布维护需要可信部署解析、账本和当前互斥授权。')
        request_id=_identity(request_id);BackupRequests._bindings(actor_digest,session_digest)
        def current():
            permit.check(queue.store)
            with queue.store._write() as db:
                row=queue._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[request_id]).fetchone())
                head=queue._head(db,row['deployment_id']);version=ApplicationVersion(**head['version'])
                queue.authorize(db,version,actor_digest,session_digest,write=True)
                queue._require_business_ready(db,row)
                if queue.authority is not None:
                    queue.authority.require_intent(db,version,actor_digest,session_digest,
                        action='cleanup',target_release=version.release_digest,original_id=row['id'])
                document=queue._capacity_document(row);result=queue._public(row)['result']
                root=db.execute('SELECT state,phase,epoch,token_hash FROM maintenance_operation WHERE id=?',
                    [version.restore_id or request_id]).fetchone()
                if (row['status']!='succeeded' or document is None or version.generation_id!=request_id
                        or result['head_fingerprint']!=head['fingerprint'] or registry.target_instance!=version.deployment_id
                        or root is None or tuple(root)!=(
                            'awaiting_cutover' if version.restore_id else ('needs_recovery' if document['state']=='held' else 'succeeded'),
                            'upgrade_cleanup_pending' if document['state']=='held' else ('local_ready' if version.restore_id else 'complete'),
                            version.root_epoch,None)):
                    raise CapacityError('原版本尚未发布、已不是当前版本或维护边界变化，预留保留。')
                operation_epoch=queue._capacity_epoch(db,row)
            return row,head,version,document,operation_epoch
        row,head,version,document,operation_epoch=current();ledger=queue.coordinator.capacity
        if document['state']=='released':
            if not ledger.completed(request_id,registry.target_instance,epoch=operation_epoch):
                raise CapacityError('原容量释放记录与主机账本不一致。')
            return queue._public(row)
        observed=verify_current(version)
        expected={'head_fingerprint':head['fingerprint'],'container_id':version.container_id,
            'release_digest':version.release_digest,'native_epoch':version.pg_epoch,'resources_unchanged':True}
        if (observed!=expected or type(observed.get('native_epoch')) is not int
                or observed.get('resources_unchanged') is not True):
            raise CapacityError('原已发布应用、数据库或资源未核对，不能结束维护。')
        latest=current()
        if (latest[0]['capacity_authentication'],latest[0]['result_hash'],latest[1]['fingerprint'])!=(
                row['capacity_authentication'],row['result_hash'],head['fingerprint']):
            raise CapacityError('原完成结果在观察期间变化。')
        if ledger._plan(registry,document['budget'])!=document['plan']:
            raise CapacityError('原容量目录或预算已变化。')
        # Do not acquire the root SQLite writer while holding the host ledger
        # writer: UI review/admission may use the opposite order. The OS permit
        # and pending gate prevent a legitimate competing deployment mutation.
        ledger.complete_verified(registry,request_id,operation_epoch,document['budget'],
            check_current=lambda:_completion_boundary(queue,request_id,document['capacity_hash'],permit=permit,
                actor=actor_digest,session=session_digest))
        queue._capacity_complete(request_id,document['capacity_hash'],permit=permit,
            actor_digest=actor_digest,session_digest=session_digest,source='authorized-recovery')
        return queue._public(queue._record(request_id))
