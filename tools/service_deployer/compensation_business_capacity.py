"""Per-child physical metadata admission and authenticated finite completion."""
import hashlib,hmac,json
from pathlib import Path
import uuid

from .backup_requests import _encoded
from .capacity import CapacityError,PHASES
from .state import InstallConflict
from .storage import StorageRegistry
from .upgrade_native_inspection import runtime_root

MB=1024**2


def plan(steps,action):
    q=steps.queue;device=runtime_root(steps.driver)
    registry=StorageRegistry(steps.version.deployment_id,{'control':q.store.root,
        'ledger':q.coordinator.capacity.root,'runtime':Path(device['path'])})
    sample=registry.discover('runtime')
    if device!={'path':sample.path,'device':sample.device,'inode':sample.inode,'mount_id':sample.mount_id}:
        raise CapacityError('补偿业务Docker元数据根变化。')
    peak={name:{'bytes':8*MB,'inodes':128} for name in ('control','ledger','runtime')}
    budget={phase:peak if phase=='provision' else {} for phase in PHASES}
    value={'id':str(uuid.uuid5(uuid.UUID(steps.execution.row['id']),'compensation-business-'+action)),
        'budget':budget,'plan':q.coordinator.capacity._plan(registry,budget),'runtime_root':device}
    return value,registry


def token(records,row,writer):
    return records.mac(b'capacity-token',{'intent':row['authentication'],'writer':writer['authentication']})


def claim(records,row,writer):
    q=records.queue;ledger=q.coordinator.capacity;value=row['contract']['capacity']
    if not isinstance(value,dict) or set(value)!={'id','budget','plan','runtime_root'}:
        raise CapacityError('补偿业务缺少封闭的独立容量合同。')
    expected=str(uuid.uuid5(uuid.UUID(writer['id']),'compensation-business-'+row['action']))
    if value['id']!=expected:raise CapacityError('补偿业务容量不是原子任务身份。')
    with ledger._read() as db:
        raw=db.execute('SELECT * FROM capacity_claim WHERE operation_id=?',[expected]).fetchone()
        actual=dict(raw) if raw is not None else None
    if actual is None:
        if row['container_id'] is not None or row['result_doc'] is not None:
            raise CapacityError('补偿业务已有物理资源却缺少原容量。')
        return None
    if (actual['instance_id']!=writer['deployment_id'] or actual['epoch']!=writer['root_epoch']
            or actual['token_hash']!=hashlib.sha256(token(records,row,writer).encode()).hexdigest()
            or json.loads(actual['plan'])!=value['plan'] or hashlib.sha256(actual['plan'].encode()).hexdigest()!=actual['fingerprint']
            or (actual['state'],actual['cursor']) not in (('active',0),('finished',len(PHASES)))):
        raise CapacityError('补偿业务独立容量的原归属或状态变化。')
    return actual


def registry(records,row,driver):
    value=row['contract']['capacity'];device=runtime_root(driver)
    q=records.queue
    result=StorageRegistry(value['plan']['instance_id'],
        {'control':q.store.root,'ledger':q.coordinator.capacity.root,'runtime':Path(device['path'])})
    sample=result.discover('runtime')
    if (device!={k:getattr(sample,k) for k in ('path','device','inode','mount_id')}
            or value['runtime_root']!=value['plan']['roots'].get('runtime')
            or row['capacity_claim'] is None or json.loads(row['capacity_claim']['plan'])!=value['plan']):
        raise CapacityError('补偿业务Docker元数据盘与容量现场或原合同不同。')
    from .historical_capacity import observe_capacity
    observe_capacity(q.coordinator,row['capacity_claim'],result,owner_id=value['id'],
        contract_hash=row['authentication'],budget=value['budget'])
    return result


def read_completion(records,db,pub,row,owned):
    raw=db.execute('SELECT document,authentication FROM upgrade_compensation_business_capacity_completion WHERE operation_id=? AND writer_id=? AND action=?',
        [pub['operation_id'],row['writer_id'],row['action']]).fetchone()
    if raw is None:return None
    if not hmac.compare_digest(raw['authentication'] or '',records.mac(b'capacity-completion',{'document':raw['document']})):
        raise InstallConflict('补偿业务容量完成审计无法认证。')
    from .compensation_cleanup import CleanupRecords,_hash
    value=json.loads(raw['document']);resolver=CleanupRecords(records.queue).request(db,value.get('resolver_id'))
    expected={'operation_id':pub['operation_id'],'writer_id':row['writer_id'],'action':row['action'],
        'intent_auth':row['authentication'],'claim_id':row['contract']['capacity']['id'],
        'claim_fingerprint':owned['fingerprint'] if owned else None,'claim_epoch':owned['epoch'] if owned else None,
        'resolver_id':resolver['id'],'resolver_auth':resolver['authentication'],'publication_hash':_hash(pub)}
    if (value!=expected or owned is None or (owned['state'],owned['cursor'])!=('finished',len(PHASES))
            or resolver['operation_id']!=pub['operation_id'] or resolver['input']['publication_hash']!=_hash(pub)
            or resolver['status'] not in ('running','needs_recovery','succeeded')
            or resolver['root_epoch'] is None or resolver['root_epoch']<owned['epoch']):
        raise InstallConflict('补偿业务容量完成审计不属于原预算和当前收尾来源。')
    return dict(raw)


def all_complete(records,db,pub):
    return all(row['capacity_claim'] is None or row['capacity_completion'] is not None
        for row in records.rows(db,pub).values())


def finish_children(execution,steps,*,verify):
    """Fresh full physical observations precede every ledger completion."""
    records=steps.records;q=steps.queue;ledger=q.coordinator.capacity;pub=steps.publication
    with q.store._write() as db:
        execution._current(db)
        if not records.ready(db,pub):raise InstallConflict('原业务尚未恢复，保留子任务容量。')
        rows=records.rows(db,pub)
    for key in rows:
        execution.check();verify()
        with q.store._write() as db:
            execution._current(db);row=records.rows(db,pub)[key]
        owned=row['capacity_claim']
        if owned is None or row['capacity_completion'] is not None:continue
        physical=registry(records,row,steps.driver);value=row['contract']['capacity']
        if owned['state']!='finished':
            ledger.complete_verified(physical,value['id'],owned['epoch'],value['budget'],
                check_current=execution.business_capacity_boundary)
        verify()
        with q.store._write() as db:
            owner,latest=execution._current(db);now=records.rows(db,pub)[key];owned=now['capacity_claim']
            if latest!=pub or owned is None or owned['state']!='finished':raise InstallConflict('补偿业务子任务容量尚未完成。')
            if now['capacity_completion'] is not None:continue
            from .compensation_cleanup import _hash
            value={'operation_id':pub['operation_id'],'writer_id':now['writer_id'],'action':now['action'],
                'intent_auth':now['authentication'],'claim_id':now['contract']['capacity']['id'],
                'claim_fingerprint':owned['fingerprint'],'claim_epoch':owned['epoch'],
                'resolver_id':owner['id'],'resolver_auth':owner['authentication'],'publication_hash':_hash(pub)}
            document=_encoded(value).decode()
            db.execute('INSERT INTO upgrade_compensation_business_capacity_completion VALUES(?,?,?,?,?)',
                [pub['operation_id'],now['writer_id'],now['action'],document,records.mac(b'capacity-completion',{'document':document})])
