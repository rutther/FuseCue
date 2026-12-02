"""Retain original-business query children after publication; observation only."""
import hashlib
import json

from .application_upgrades import authenticated_upgrade_step
from .state import InstallConflict
from .upgrade_business_inspection import UpgradeBusinessInspection
from .upgrade_native_inspection import UpgradeNativeInspection
from .upgrade_recovery import UpgradeRecoveryRequests


def _parser(queue):
    value=object.__new__(UpgradeBusinessInspection);value.queue=queue
    return value


def _capacity_record(queue,row,parent,retired):
    ledger=queue.coordinator.capacity;value=row['input']
    if ledger is None:raise InstallConflict('历史业务查询缺少主机容量账本。')
    with ledger._read() as db:
        raw=db.execute('SELECT * FROM capacity_claim WHERE operation_id=?',[row['id']]).fetchone()
        claim=dict(raw) if raw is not None else None
    if claim is not None and (claim['state']!='finished' or claim['cursor']!=4
            or claim['instance_id']!=parent['deployment_id'] or claim['epoch']!=value['recovery_epoch']
            or json.loads(claim['plan'])!=value['plan']
            or hashlib.sha256(claim['plan'].encode()).hexdigest()!=claim['fingerprint']):
        raise InstallConflict('历史业务查询自己的容量尚未闭合。')
    identity=row['container_id'] or (retired or {}).get('observed_container_id')
    if identity is not None and claim is None:raise InstallConflict('历史业务查询缺少原容量。')
    if (identity is None and (row['result_doc'] is not None
            or claim is not None and (retired or {}).get('kind')!='not_started_no_child')):
        raise InstallConflict('历史业务查询未执行证明与容量不同。')
    return claim


def history_records(queue,db,parent):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='application_upgrade_business_inspection'").fetchone():return ()
    parser=_parser(queue);reader=object.__new__(UpgradeRecoveryRequests);reader.queue=queue
    rows=db.execute('SELECT * FROM application_upgrade_business_inspection WHERE upgrade_id=? ORDER BY id',[parent['id']]).fetchall()
    if len(rows)>64:raise InstallConflict('历史业务查询数量超过有界范围。')
    result=[]
    for raw in rows:
        row=parser._authenticated(raw);value=row['input']
        creator=reader._authenticated(db.execute('SELECT * FROM application_upgrade_recovery WHERE id=?',[parser._creator_id(row)]).fetchone())
        steps=[authenticated_upgrade_step(queue,db,parent,'business_'+action) for action in ('close','pause')]
        matching=[s for s in steps if s is not None and s['contract_hash']==value['original_step_hash']
            and s['container_id']==value['original_container_id']]
        if (row['upgrade_id']!=parent['id'] or value['upgrade_hash']!=parent['input_hash']
                or creator['upgrade_id']!=parent['id'] or creator['input_hash']!=value['recovery_hash']
                or creator['expected_head']!=parent['expected_head'] or value['recovery_epoch']>creator['epoch']
                or len(matching)!=1):raise InstallConflict('历史业务查询未绑定原步骤和新授权。')
        retired=parser._retirement(db,row)
        if row['completion_auth'] is None and retired is None:raise InstallConflict('历史业务查询的容量或执行结果仍未核对。')
        result.append((dict(raw),retired,_capacity_record(queue,row,parent,retired)))
    return tuple(result)


def resource_ids(queue,records):
    parser=_parser(queue);ids=[]
    for raw,retired,claim in records:
        row=parser._authenticated(raw);identity=row['container_id'] or (retired or {}).get('observed_container_id')
        if identity is not None:ids.append(identity)
    if len(ids)!=len(set(ids)):raise InstallConflict('历史业务查询重复使用了CID。')
    return tuple(ids)


def inspect_resources(queue,records,parent,driver,transition,environment):
    parser=_parser(queue);states={};names=set()
    for raw,retired,prior_claim in records:
        row=parser._authenticated(raw);value=row['input']
        if (value['transition_hash']!=hashlib.sha256(transition.document()).hexdigest()
                or value['image_id']!=driver.image or value['environment_hash']!=parser._mac(b'environment',environment)):
            raise InstallConflict('历史业务查询不是原驱动、转换和分离角色环境。')
        job=parser._job(driver,transition,environment,row['id'])
        if job.name!=value['job_name']:raise InstallConflict('历史业务查询名称已变化。')
        claim=_capacity_record(queue,row,parent,retired)
        if claim!=prior_claim:raise InstallConflict('历史业务查询容量在物理检查期间变化。')
        identity=row['container_id'] or (retired or {}).get('observed_container_id')
        if identity is None:
            if (job._inspect(job.name) is not None or row['result_doc'] is not None
                    or claim is not None and (retired or {}).get('kind')!='not_started_no_child'):
                raise InstallConflict('历史业务查询未执行证明与实际资源不同。')
            continue
        if claim is None:raise InstallConflict('历史业务查询缺少原容量。')
        actual=UpgradeNativeInspection._inactive(job)
        if actual['Id']!=identity:raise InstallConflict('历史业务查询CID与原观察不同。')
        if row['result_doc'] is not None:
            job.receipt(json.loads(row['result_doc']))
            if actual['State']['Status']!='exited' or actual['State'].get('ExitCode')!=0:
                raise InstallConflict('历史业务查询成功结果与实际退出状态不同。')
        if identity in states:raise InstallConflict('历史业务查询重复使用CID。')
        states[identity]=(actual['State']['Status'],False);names.add(job.name)
    return states,names
