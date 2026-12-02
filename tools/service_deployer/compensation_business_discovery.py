"""New-authority, observation-only adoption of a missing restore child CID.

The creator's original NULL row stays immutable. A fixed-name candidate is
accepted only after a complete current recipe/native/resource observation.
"""
import hmac,json

from .application_versions import ApplicationVersion,_digest
from .backup_requests import _encoded
from .published_business_discovery import find_business_job
from .state import InstallConflict

TABLE='upgrade_compensation_business_discovery'


def read_discovery(records,db,pub,previous,creator):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",[TABLE]).fetchone():return None
    raw=db.execute('SELECT document,authentication FROM '+TABLE+' WHERE operation_id=? AND writer_id=? AND action=?',
        [pub['operation_id'],previous['writer_id'],previous['action']]).fetchone()
    if raw is None:return None
    if not hmac.compare_digest(raw['authentication'] or '',records.mac(b'discovery',{'document':raw['document']})):
        raise InstallConflict('补偿业务CID发现无法认证。')
    value=json.loads(raw['document'])
    if (set(value)!={'previous','observed_container_id','resolver_id','resolver_auth','publication_hash','state'}
            or _encoded(value).decode()!=raw['document'] or value['previous']!=previous
            or previous['container_id'] is not None or previous['result_doc'] is not None
            or creator['status']!='needs_recovery' or creator['token_hash'] is not None
            or value['resolver_id']==creator['id'] or not _digest(value['observed_container_id'])
            or value['state'] not in ('created','exited')):
        raise InstallConflict('补偿业务CID发现没有保留准确的原NULL事实。')
    from .compensation_cleanup import CleanupRecords,_hash
    resolver=CleanupRecords(records.queue).request(db,value['resolver_id'])
    if (resolver['authentication']!=value['resolver_auth'] or resolver['operation_id']!=pub['operation_id']
            or resolver['input'].get('restore_business_requested') is not True
            or value['publication_hash']!=_hash(pub) or resolver['input']['publication_hash']!=_hash(pub)
            or resolver['root_epoch'] is None or resolver['root_epoch']<=creator['root_epoch']
            or resolver['status'] not in ('running','needs_recovery','succeeded')):
        raise InstallConflict('补偿业务CID发现不属于独立的新维护授权。')
    return dict(raw)


def confirm(execution,inspector):
    from .compensation_cleanup import CleanupExecution,_hash
    from .compensation_business_steps import CompensationBusinessRecords
    from .restored_upgrade_inspector import RestoredDeploymentInspector,RestoredResourceObservation
    if (not isinstance(execution,CleanupExecution) or not isinstance(inspector,RestoredDeploymentInspector)
            or execution.requests.queue.coordinator is not inspector.coordinator):
        raise ValueError('补偿业务发现需要当前收尾身份及同一完整物理检查器。')
    q=execution.requests.queue;records=CompensationBusinessRecords(q)
    def current(db):
        row,pub=execution._current(db);version=ApplicationVersion(**pub['version'])
        if q.authority is None:raise PermissionError('补偿业务发现需要独立Root范围。')
        v=row['input'];q.authority.require_intent(db,version,v['actor_hash'],v['session_hash'],
            action='restore_business',target_release=version.release_digest,original_id=pub['original_id'])
        if v.get('restore_business_requested') is not True:raise PermissionError('原请求没有确认恢复业务及其核对。')
        return row,pub,version
    with q.store._write() as db:
        _,pub=execution._current(db);rows=records.rows(db,pub)
        missing={key:row for key,row in rows.items() if row['container_id'] is None}
        if not missing:return ()
        owner,pub,version=current(db)
        for creator_id,action in missing:
            creator=execution.requests.records.request(db,creator_id)
            if (creator_id==owner['id'] or creator['status']!='needs_recovery' or creator['token_hash'] is not None
                    or creator['root_epoch']>=owner['root_epoch']):raise InstallConflict('原补偿业务执行者尚未独立结束。')
    candidates={}
    for key,row in missing.items():
        execution.check();identity=find_business_job(row['contract']['name'])
        if identity is not None:candidates[key]=identity
    if not candidates:return ()
    if len(set(candidates.values()))!=len(candidates):raise InstallConflict('多个补偿业务意图指向同一候选CID。')
    proof=inspector.inspect_compensation_business_discovery(version,permit=execution.permit,candidates=candidates)
    if (type(proof) is not RestoredResourceObservation or proof.components.version!=version
            or proof.head_fingerprint!=pub['published_head']):raise InstallConflict('补偿业务发现未证明当前完整现场。')
    states={row.container_id:row for row in proof.inventory.containers}
    if any(identity not in states or states[identity].status not in ('created','exited') or states[identity].running is not False
            for identity in candidates.values()):raise InstallConflict('补偿业务候选尚未静止。')
    with q.store._write() as db:
        owner,latest,now=current(db)
        if latest!=pub or now!=version or records.rows(db,pub)!=rows:raise InstallConflict('发现期间补偿业务原事实变化。')
        for key,identity in candidates.items():
            writer,action=key
            previous=dict(db.execute('SELECT * FROM upgrade_compensation_business_step WHERE operation_id=? AND writer_id=? AND action=?',
                [pub['operation_id'],writer,action]).fetchone())
            value={'previous':previous,'observed_container_id':identity,'resolver_id':owner['id'],
                'resolver_auth':owner['authentication'],'publication_hash':_hash(pub),'state':states[identity].status}
            document=_encoded(value).decode()
            if len(document.encode())>131072:raise InstallConflict('补偿业务发现审计超过有界预算。')
            db.execute('INSERT INTO '+TABLE+' VALUES(?,?,?,?,?)',[pub['operation_id'],writer,action,document,
                records.mac(b'discovery',{'document':document})])
    inspector.inspect(version,permit=execution.permit);execution.check()
    return tuple(sorted(candidates))
