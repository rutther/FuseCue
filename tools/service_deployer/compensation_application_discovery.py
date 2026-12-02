"""New-grant application discovery, preserving the missing old observation.

A name yields an untrusted candidate only. Exact application/native/whole-host
contracts are inspected before the immutable before-image audit and current
pointer commit together. No container is created, started, stopped or removed.
"""
import hmac,json,math,re,time

from .application_versions import _digest
from .backup_requests import _encoded
from .docker_control import DockerControl
from .state import InstallConflict
from .upgrade_compensation_native import require_root

TABLE='upgrade_compensation_application_discovery'
STEP_FIELDS={'operation_id','step','document','authentication','container_id','observation_grant',
    'observation_auth','result_doc','result_grant','result_auth'}
FIELDS={'schema_version','operation_id','operation_auth','previous','container_id','observed_state',
    'grant_id','grant_auth','root_epoch','created_at'}


def _timestamp():return time.time()


def find_application(name):
    if not isinstance(name,str) or re.fullmatch('siteos-cv-app-[a-f0-9]{24}-g[a-f0-9]{20}',name) is None:
        raise ValueError('应用候选必须来自原批准代次的固定名称。')
    row=DockerControl()._inspect(name)
    if row is None:return None
    if not _digest(row.get('Id')):raise InstallConflict('应用候选没有明确CID。')
    return row['Id']


def _audit(o,db,plan,step,*,native=False):
    if type(native) is not bool:raise ValueError('发现审计需要封闭步骤类型。')
    table='upgrade_compensation_native_discovery' if native else TABLE
    name='database' if native else 'application'
    purpose=b'native-discovery' if native else b'application-discovery'
    states=('created','exited') if native else ('created','running')
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",[table]).fetchone() is None:return None
    raw=db.execute('SELECT * FROM '+table+' WHERE operation_id=?',[plan['id']]).fetchone()
    if raw is None:return None
    raw=dict(raw);doc=raw['document']
    if (not isinstance(doc,str) or len(doc.encode())>131072 or not isinstance(raw['authentication'],str)
            or not hmac.compare_digest(raw['authentication'],o._mac(purpose,{'document':doc}))):
        raise InstallConflict('应用发现审计无法认证。')
    try:
        v=json.loads(doc)
        if not isinstance(v,dict) or set(v)!=FIELDS or _encoded(v).decode()!=doc:raise ValueError()
        previous=v['previous'];writer=o._grant(db,v['grant_id']);creator=o._grant(db,step['input']['grant_id'])
        if (type(v['schema_version']) is not int or v['schema_version']!=1 or v['operation_id']!=plan['id']
                or v['operation_auth']!=plan['authentication'] or raw['operation_id']!=plan['id']
                or not isinstance(previous,dict) or set(previous)!=STEP_FIELDS
                or any(previous[k]!=step[k] for k in ('operation_id','step','document','authentication'))
                or any(previous[k] is not None for k in STEP_FIELDS-{'operation_id','step','document','authentication'})
                or step['step']!=name or not _digest(v['container_id']) or step['container_id']!=v['container_id']
                or step['observation_grant']!=writer['id'] or writer['operation_id']!=plan['id']
                or writer['input']['operation_auth']!=plan['authentication'] or writer['authentication']!=v['grant_auth']
                or type(v['root_epoch']) is not int or writer['root_epoch']!=v['root_epoch']
                or creator['root_epoch'] is None or v['root_epoch']<=creator['root_epoch']
                or v['observed_state'] not in states or type(v['created_at']) not in (int,float)
                or not math.isfinite(v['created_at']) or not writer['input']['created_at']<=v['created_at']<writer['input']['expires_at']):raise ValueError()
    except (ValueError,TypeError,KeyError):raise InstallConflict('应用发现审计不属于原NULL事实、代次或真实新观察者。') from None
    return raw,v


def application_observation_auth(o,db,plan,step,normal):
    """Missing audit cannot fall back to a normal creator observation MAC."""
    found=_audit(o,db,plan,step)
    if found is None:return normal
    raw,v=found
    return o._mac(b'discovered-application-cid',{'input':step['authentication'],'container_id':v['container_id'],
        'grant':v['grant_auth'],'discovery_auth':raw['authentication']})


class CompensationApplicationDiscovery:
    def __init__(self,driver):
        from .upgrade_compensation_application import CompensationApplicationDriver
        if not isinstance(driver,CompensationApplicationDriver):raise ValueError('应用发现必须使用真实补偿应用执行器。')
        self.driver,self.inspector=driver,driver.inspector
        self.queue=self.inspector.queue;self.store=self.queue.store
        with self.store._write() as db:
            db.execute('CREATE TABLE IF NOT EXISTS '+TABLE+'(operation_id TEXT PRIMARY KEY,document TEXT NOT NULL,authentication TEXT NOT NULL)')

    def confirm(self,execution,*,confirmation):
        from .upgrade_compensation_state import CompensationExecution
        if (not isinstance(execution,CompensationExecution) or execution.operations.queue is not self.queue
                or confirmation!='CONFIRM DISCOVERED COMPENSATION APPLICATION'):
            raise ValueError('发现需要明确原补偿应用及同一Root新授权。')
        require_root();o=execution.operations
        with self.store._write() as db:
            plan,grant=execution._current(db);step=o._steps(db,plan).get('application')
            if step is None:raise InstallConflict('缺少原应用创建意图。')
            previous=dict(db.execute('SELECT * FROM upgrade_compensation_step WHERE operation_id=? AND step=?',[plan['id'],'application']).fetchone())
            found=_audit(o,db,plan,step)
            if found is None:
                creator=o._grant(db,step['input']['grant_id'])
                if (grant['id']==creator['id'] or grant['root_epoch']<=creator['root_epoch']
                        or any(previous[k] is not None for k in STEP_FIELDS-{'operation_id','step','document','authentication'})):
                    raise InstallConflict('只能由后续新授权发现原缺失观察，不能覆盖已有CID或结果。')
        if found is not None:
            self.inspector.inspect_application_readback(execution,application_phase='current')
            return found[1]
        candidate=find_application(step['contract']['name'])
        if candidate is None:raise InstallConflict('没有可完整核对的原应用候选，未登记发现。')
        scene=self.inspector.inspect_application_discovery(execution,candidate_id=candidate)
        actual=scene.observation.compensated_application_id;state=scene.observation.compensated_application_state
        if actual!=candidate or state not in ('created','running'):raise InstallConflict('完整应用发现与原候选不同。')
        with self.store._write() as db:
            current,writer=execution._current(db)
            raw=dict(db.execute('SELECT * FROM upgrade_compensation_step WHERE operation_id=? AND step=?',[plan['id'],'application']).fetchone())
            if current!=plan or writer!=grant or raw!=previous:raise InstallConflict('发现核对期间原意图、NULL记录或授权发生变化。')
            observed_at=_timestamp()
            if (type(observed_at) not in (int,float) or not math.isfinite(observed_at)
                    or not grant['input']['created_at']<=observed_at<grant['input']['expires_at']):
                raise InstallConflict('发现授权已到提交期限，未写入不可恢复的过期观察。')
            v={'schema_version':1,'operation_id':plan['id'],'operation_auth':plan['authentication'],'previous':previous,
                'container_id':candidate,'observed_state':state,'grant_id':grant['id'],'grant_auth':grant['authentication'],
                'root_epoch':grant['root_epoch'],'created_at':observed_at}
            doc=_encoded(v).decode()
            if len(doc.encode())>131072:raise InstallConflict('应用发现审计超过原有界控制预算。')
            auth=o._mac(b'application-discovery',{'document':doc})
            observation=o._mac(b'discovered-application-cid',{'input':step['authentication'],'container_id':candidate,
                'grant':grant['authentication'],'discovery_auth':auth})
            db.execute('INSERT INTO '+TABLE+' VALUES(?,?,?)',[plan['id'],doc,auth])
            db.execute('UPDATE upgrade_compensation_step SET container_id=?,observation_grant=?,observation_auth=? WHERE operation_id=? AND step=?',
                [candidate,grant['id'],observation,plan['id'],'application'])
        self.inspector.inspect_application_readback(execution,application_phase='current')
        return v
