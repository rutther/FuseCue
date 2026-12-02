"""Fresh discovery of a write-attempt child, never readonly retirement.

Retain the NULL before-image and actual new observer; commit its linked
observation MAC/current pointer atomically. Candidate names are not ownership.
An exited process is not a conversion receipt and cannot authorize replay.
"""
import hmac,json,math,time

from .application_versions import _digest
from .backup_requests import _encoded,_identity
from .state import InstallConflict
from .upgrade_compensation_native import require_root
from .upgrade_compensation_query import discover_candidate as find_attempt

TABLE='upgrade_compensation_attempt_discovery'
ROW_FIELDS={'id','operation_id','document','authentication','container_id','observation_auth',
    'result_doc','result_auth','completion_doc','completion_auth','retirement_doc','retirement_auth'}
FIELDS={'schema_version','attempt_id','operation_id','operation_auth','previous','container_id','observed_state',
    'grant_id','grant_auth','root_epoch','created_at'}


def _timestamp():return time.time()


def _audit(records,db,execution,plan,row):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",[TABLE]).fetchone() is None:return None
    raw=db.execute('SELECT * FROM '+TABLE+' WHERE attempt_id=?',[row['id']]).fetchone()
    if raw is None:return None
    raw=dict(raw);doc=raw['document']
    if (not isinstance(doc,str) or len(doc.encode())>131072 or not isinstance(raw['authentication'],str)
            or not hmac.compare_digest(raw['authentication'],records._mac(b'discovery',{'document':doc}))):
        raise InstallConflict('执行尝试发现审计无法认证。')
    try:
        v=json.loads(doc)
        if not isinstance(v,dict) or set(v)!=FIELDS or _encoded(v).decode()!=doc:raise ValueError()
        previous=v['previous'];o=execution.operations;writer=o._grant(db,v['grant_id']);creator=o._grant(db,row['id'])
        if (type(v['schema_version']) is not int or v['schema_version']!=1 or v['attempt_id']!=row['id']
                or raw['attempt_id']!=row['id'] or v['operation_id']!=plan['id'] or raw['operation_id']!=plan['id']
                or v['operation_auth']!=plan['authentication'] or row['operation_id']!=plan['id']
                or not isinstance(previous,dict) or set(previous)!=ROW_FIELDS
                or any(previous[k]!=row[k] for k in ('id','operation_id','document','authentication'))
                or any(previous[k] is not None for k in ROW_FIELDS-{'id','operation_id','document','authentication'})
                or not _digest(v['container_id']) or row['container_id']!=v['container_id']
                or writer['operation_id']!=plan['id'] or writer['input']['operation_auth']!=plan['authentication']
                or writer['authentication']!=v['grant_auth'] or type(v['root_epoch']) is not int
                or writer['root_epoch']!=v['root_epoch'] or creator['root_epoch'] is None
                or v['root_epoch']<=creator['root_epoch'] or v['observed_state'] not in ('created','exited')
                or type(v['created_at']) not in (int,float) or not math.isfinite(v['created_at'])
                or not writer['input']['created_at']<=v['created_at']<writer['input']['expires_at']):raise ValueError()
    except (ValueError,TypeError,KeyError):raise InstallConflict('执行尝试发现不属于原NULL事实、准确合同和真实新授权。') from None
    return raw,v


def attempt_observation_auth(records,db,execution,plan,row,normal):
    found=_audit(records,db,execution,plan,row)
    if found is None:return normal
    raw,v=found
    return records._mac(b'discovered-cid',{'input':row['authentication'],'container_id':v['container_id'],
        'grant':v['grant_auth'],'discovery_auth':raw['authentication']})


class CompensationAttemptDiscovery:
    def __init__(self,driver):
        from .upgrade_compensation_attempt import CompensationAttemptDriver
        if not isinstance(driver,CompensationAttemptDriver):raise ValueError('发现必须使用真实原生执行尝试驱动。')
        self.driver,self.records,self.inspector=driver,driver.records,driver.inspector
        self.queue,self.store=self.records.queue,self.records.store
        with self.store._write() as db:
            db.execute('CREATE TABLE IF NOT EXISTS '+TABLE+'(attempt_id TEXT PRIMARY KEY,operation_id TEXT NOT NULL,document TEXT NOT NULL,authentication TEXT NOT NULL)')

    def confirm(self,execution,attempt_id,*,confirmation):
        from .upgrade_compensation_state import CompensationExecution
        if (not isinstance(execution,CompensationExecution) or execution.operations.queue is not self.queue
                or confirmation!='CONFIRM DISCOVERED NATIVE ATTEMPT'):
            raise ValueError('发现需要明确原写入尝试及同一Root新授权。')
        require_root();attempt_id=_identity(attempt_id);o=execution.operations
        with self.store._write() as db:
            plan,grant=execution._current(db)
            row=self.records._record(db,execution,db.execute('SELECT * FROM '+self.records.TABLE+' WHERE id=?',[attempt_id]).fetchone())
            previous=dict(db.execute('SELECT * FROM '+self.records.TABLE+' WHERE id=?',[attempt_id]).fetchone())
            found=_audit(self.records,db,execution,plan,row)
            if found is None:
                creator=o._grant(db,attempt_id)
                if (grant['id']==creator['id'] or grant['root_epoch']<=creator['root_epoch']
                        or any(previous[k] is not None for k in ROW_FIELDS-{'id','operation_id','document','authentication'})):
                    raise InstallConflict('只能由后续新授权发现原缺失的执行尝试观察。')
        if found is not None:
            self.inspector.inspect_for_child_cleanup(execution,reverse_phase='pending_reverse')
            return found[1]
        candidate=find_attempt(row['input']['job_name'])
        if candidate is None:raise InstallConflict('没有完整核对的原写入子任务候选。')
        scene=self.inspector.inspect_attempt_discovery(execution,attempt_id=attempt_id,candidate_id=candidate)
        # The scene checks native state but does not infer any committed fact
        # from this physical inactive state. Result/stdout stay absent.
        resources,_=self.records.resources(execution,scene.components,self.inspector.producer,scene.registry,
            discovery=(attempt_id,candidate))
        resource=next((r for r in resources if r.container_id==candidate),None)
        if resource is None or resource.status not in ('created','exited'):raise InstallConflict('原候选未得到准确inactive证明。')
        with self.store._write() as db:
            current,writer=execution._current(db)
            raw=dict(db.execute('SELECT * FROM '+self.records.TABLE+' WHERE id=?',[attempt_id]).fetchone())
            if current!=plan or writer!=grant or raw!=previous:raise InstallConflict('发现期间原尝试或授权变化。')
            observed_at=_timestamp()
            if (type(observed_at) not in (int,float) or not math.isfinite(observed_at)
                    or not grant['input']['created_at']<=observed_at<grant['input']['expires_at']):
                raise InstallConflict('发现授权已到提交期限，未登记过期观察。')
            v={'schema_version':1,'attempt_id':attempt_id,'operation_id':plan['id'],'operation_auth':plan['authentication'],
                'previous':previous,'container_id':candidate,'observed_state':resource.status,'grant_id':grant['id'],
                'grant_auth':grant['authentication'],'root_epoch':grant['root_epoch'],'created_at':observed_at}
            doc=_encoded(v).decode()
            if len(doc.encode())>131072:raise InstallConflict('执行尝试发现超过原有界控制预算。')
            auth=self.records._mac(b'discovery',{'document':doc})
            observation=self.records._mac(b'discovered-cid',{'input':row['authentication'],'container_id':candidate,
                'grant':grant['authentication'],'discovery_auth':auth})
            db.execute('INSERT INTO '+TABLE+' VALUES(?,?,?,?)',[attempt_id,plan['id'],doc,auth])
            db.execute('UPDATE '+self.records.TABLE+' SET container_id=?,observation_auth=? WHERE id=?',[candidate,observation,attempt_id])
        self.inspector.inspect_for_child_cleanup(execution,reverse_phase='pending_reverse')
        return v
