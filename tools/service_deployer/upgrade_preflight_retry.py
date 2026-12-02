"""Closed lineage for a fresh attempt after a proven preflight-only failure.

This never resets an old request. Its immutable association is part of the new
request's input MAC, while the ordinary unique-head queue and current authority
still decide admission. Physical work goes through the usual fresh preflight.
"""
import json

from .application_versions import _digest
from .backup_requests import _encoded,_identity
from .state import InstallConflict

FIELDS={'schema_version','operation_id','operation_input_hash','predecessor_id',
    'predecessor_input_hash','predecessor_epoch','attempt_number'}


def parse_retry(row):
    doc=row.get('retry_doc');parent=row.get('retry_of')
    if doc is None:
        if parent is not None:raise InstallConflict('升级尝试缺少已认证的原操作关联。')
        return None
    try:
        if not isinstance(doc,str) or len(doc.encode())>4096:raise ValueError()
        value=json.loads(doc)
        if (not isinstance(value,dict)
                or set(value)!=FIELDS or _encoded(value).decode()!=doc
                or type(value['schema_version']) is not int or value['schema_version']!=1
                or type(value['predecessor_epoch']) is not int or value['predecessor_epoch']<1
                or type(value['attempt_number']) is not int or not 2<=value['attempt_number']<=64
                or not all(_digest(value[k]) for k in ('operation_input_hash','predecessor_input_hash'))
                or value['predecessor_id']!=parent or parent==row['id']
                or value['operation_id']==row['id'] or row.get('guard_doc') is None):raise ValueError()
        _identity(value['operation_id']);_identity(parent)
        if value['attempt_number']==2 and (value['operation_id']!=parent
                or value['operation_input_hash']!=value['predecessor_input_hash']):raise ValueError()
        return value
    except (ValueError,TypeError,KeyError):
        raise InstallConflict('升级尝试关联不是封闭的原操作合同。') from None


def bind_retry(queue,db,parent_id,epoch,version,*,deployment_id,target_release,expected_head,mode,reverts,approval_doc):
    parent=queue._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[_identity(parent_id)]).fetchone(),db=db)
    if ((parent['status'],parent['phase'],parent['epoch'],parent['root_epoch'],parent['token_hash'])
            !=('failed','preflight_failed',epoch,None,None)
            or parent['guard_doc'] is None
            or any(parent[k] is not None for k in ('capacity_doc','result_doc','result_hash'))
            or tuple(parent[k] for k in ('deployment_id','target_release','expected_head','mode','reverts','approval_doc'))
                !=(deployment_id,target_release,expected_head,mode,reverts,approval_doc)):
        raise InstallConflict('原任务不是同一指针、目标和代次下的未执行前检失败。')
    queue.no_execution._clean(db,parent,version)
    previous=parse_retry(parent)
    number=previous['attempt_number']+1 if previous else 2
    if number>64:raise InstallConflict('原操作的前检尝试达到有界上限，必须明确核对。')
    return _encoded({'schema_version':1,'operation_id':previous['operation_id'] if previous else parent['id'],
        'operation_input_hash':previous['operation_input_hash'] if previous else parent['input_hash'],
        'predecessor_id':parent['id'],'predecessor_input_hash':parent['input_hash'],
        'predecessor_epoch':epoch,'attempt_number':number}).decode()


def verify_ancestry(queue,row,*,db=None):
    """Authenticate actual retained ancestors in one bounded read snapshot."""
    if parse_retry(row) is None:return
    if db is None:
        from .control_readonly import ReadOnlyControlStore
        with ReadOnlyControlStore(queue.store.root)._write() as reader:
            return verify_ancestry(queue,row,db=reader)
    current=row;seen={row['id']}
    fields=('deployment_id','target_release','expected_head','mode','reverts','approval_doc')
    for _ in range(63):
        proof=parse_retry(current)
        if proof is None:raise InstallConflict('升级尝试的原操作链未完整到达已保留根记录。')
        parent=queue._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',
            [proof['predecessor_id']]).fetchone(),db=db,_verify_ancestry=False)
        if (parent['id'] in seen or parent['input_hash']!=proof['predecessor_input_hash']
                or (parent['status'],parent['phase'],parent['epoch'],parent['root_epoch'],parent['token_hash'])
                    !=('failed','preflight_failed',proof['predecessor_epoch'],None,None)
                or any(parent[k] is not None for k in ('capacity_doc','result_doc','result_hash'))
                or tuple(parent[k] for k in fields)!=tuple(row[k] for k in fields)
                or db.execute('SELECT 1 FROM application_upgrade_step WHERE request_id=?',[parent['id']]).fetchone()):
            raise InstallConflict('原操作祖先记录、未执行状态或批准目标发生变化。')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deployment_secret'").fetchone():
            if db.execute('SELECT 1 FROM deployment_secret WHERE label=?',['application-upgrade-env:'+parent['id']]).fetchone():
                raise InstallConflict('原操作祖先出现了私有执行环境，未继续重试。')
        seen.add(parent['id']);previous=parse_retry(parent)
        if previous is None:
            if (proof['attempt_number']!=2 or (parent['id'],parent['input_hash'])
                    !=(proof['operation_id'],proof['operation_input_hash'])):
                raise InstallConflict('升级尝试没有绑定实际保留的原操作。')
            return
        if ((previous['operation_id'],previous['operation_input_hash'],previous['attempt_number'])
                !=(proof['operation_id'],proof['operation_input_hash'],proof['attempt_number']-1)):
            raise InstallConflict('升级尝试祖先的逻辑身份或顺序不同。')
        current=parent
    raise InstallConflict('升级尝试祖先链超过有界范围。')


def public_lineage(row):
    value=parse_retry(row)
    return {'operation_id':value['operation_id'] if value else row['id'],
        'previous_attempt_id':value['predecessor_id'] if value else None,
        'attempt_number':value['attempt_number'] if value else 1}


def retry_capability(queue,identity,deployment_id,*,actor_digest,session_digest):
    """A read-only offer; submission repeats every check with current authority."""
    from .application_versions import ApplicationVersion
    from .backup_requests import BackupRequests
    BackupRequests._bindings(actor_digest,session_digest)
    with queue.store._write() as db:
        head=queue._head(db,deployment_id);version=ApplicationVersion(**head['version'])
        queue.authorize(db,version,actor_digest,session_digest,write=False)
        row=queue._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',
            [_identity(identity)]).fetchone(),db=db)
        if row['deployment_id']!=deployment_id:raise InstallConflict('原升级不属于当前选择的部署。')
        result={'id':row['id'],'deployment_id':deployment_id,'supported':False,'asynchronous':True,
            'expected_epoch':None,'successor_id':None,'reason':'disabled',
            'target_release':row['target_release'],'expected_head':row['expected_head']}
        if queue.backend is None:return result
        if (row['status'],row['phase'],row['root_epoch'],row['token_hash'])!=('failed','preflight_failed',None,None):
            return result|{'reason':'not_preflight_failure'}
        child=db.execute('SELECT * FROM application_upgrade_request WHERE retry_of=?',[row['id']]).fetchone()
        if child is not None:
            child=queue._authenticated(child,db=db)
            return result|{'reason':'successor_exists','successor_id':child['id']}
        if head['fingerprint']!=row['expected_head']:return result|{'reason':'head_changed'}
        lineage=parse_retry(row)
        if lineage and lineage['attempt_number']>=64:return result|{'reason':'limit_reached'}
        try:
            queue.authorize(db,version,actor_digest,session_digest,write=True)
            if queue.authority is not None:
                queue.authority.require_intent(db,version,actor_digest,session_digest,action=row['mode'],
                    target_release=row['target_release'],original_id=row['reverts'])
            queue._ready_root(db,version)
            approval=queue.catalog.approve(version.release_digest,version.image_id,row['target_release'],mode=row['mode'])
            if approval.document().decode()!=row['approval_doc']:raise InstallConflict('原批准目标已变化。')
            if row['guard_doc'] is None or any(row[k] is not None for k in ('capacity_doc','result_doc','result_hash')):
                raise InstallConflict('原请求没有完整的未执行前检边界。')
            queue.no_execution._clean(db,row,version,read_only=True)
        except PermissionError:return result|{'reason':'authorization_required'}
        except ValueError:return result|{'reason':'resources_pending'}
        return result|{'supported':True,'expected_epoch':row['epoch'],'reason':'available'}
