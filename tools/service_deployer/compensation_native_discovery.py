"""Discover the original reverse child under fresh, explicit authority.

The original NULL before-image and missing stdout remain facts. A candidate
is never owned by name alone; all native/job/inventory contracts precede the
atomic audit and current CID. Discovery itself never starts or converts.
"""
import math,time

from .backup_requests import _encoded
from .compensation_application_discovery import _audit as step_audit,STEP_FIELDS
from .state import InstallConflict
from .upgrade_compensation_native import require_root
from .upgrade_compensation_query import discover_candidate as find_native

TABLE='upgrade_compensation_native_discovery'


def _timestamp():return time.time()


def native_observation_auth(o,db,plan,step,normal):
    found=step_audit(o,db,plan,step,native=True)
    if found is None:return normal
    raw,v=found
    return o._mac(b'discovered-native-cid',{'input':step['authentication'],'container_id':v['container_id'],
        'grant':v['grant_auth'],'discovery_auth':raw['authentication']})


class CompensationNativeDiscovery:
    def __init__(self,driver):
        from .upgrade_compensation_native import CompensationNativeDriver
        if not isinstance(driver,CompensationNativeDriver):raise ValueError('反向任务发现需要真实补偿原生驱动。')
        self.driver,self.inspector=driver,driver.inspector
        self.queue=self.inspector.queue;self.store=self.queue.store
        with self.store._write() as db:
            db.execute('CREATE TABLE IF NOT EXISTS '+TABLE+'(operation_id TEXT PRIMARY KEY,document TEXT NOT NULL,authentication TEXT NOT NULL)')

    def confirm(self,execution,*,confirmation):
        from .upgrade_compensation_state import CompensationExecution
        if (not isinstance(execution,CompensationExecution) or execution.operations.queue is not self.queue
                or confirmation!='CONFIRM DISCOVERED REVERSE NATIVE'):
            raise ValueError('发现需要明确原反向任务及同一Root新授权。')
        require_root();o=execution.operations
        with self.store._write() as db:
            plan,grant=execution._current(db);step=o._steps(db,plan).get('database')
            if step is None:raise InstallConflict('缺少原反向任务创建意图。')
            previous=dict(db.execute("SELECT * FROM upgrade_compensation_step WHERE operation_id=? AND step='database'",[plan['id']]).fetchone())
            found=step_audit(o,db,plan,step,native=True)
            if found is None:
                creator=o._grant(db,step['input']['grant_id'])
                if (grant['id']==creator['id'] or grant['root_epoch']<=creator['root_epoch']
                        or any(previous[k] is not None for k in STEP_FIELDS-{'operation_id','step','document','authentication'})):
                    raise InstallConflict('只能由后续新授权发现原全NULL观察，不能覆盖已有结果。')
        if found is not None:
            self.inspector.inspect_reverse_discovery(execution,candidate_id=found[1]['container_id'])
            return found[1]
        candidate=find_native(step['contract']['name'])
        if candidate is None:raise InstallConflict('没有可完整核对的原反向任务候选。')
        scene=self.inspector.inspect_reverse_discovery(execution,candidate_id=candidate)
        state=scene.observation.reverse_state
        if scene.observation.reverse_id!=candidate or state not in ('created','exited'):
            raise InstallConflict('完整反向任务发现与inactive候选不同。')
        with self.store._write() as db:
            current,writer=execution._current(db)
            raw=dict(db.execute("SELECT * FROM upgrade_compensation_step WHERE operation_id=? AND step='database'",[plan['id']]).fetchone())
            if current!=plan or writer!=grant or raw!=previous:raise InstallConflict('发现期间原意图、NULL事实或授权变化。')
            observed_at=_timestamp()
            if (type(observed_at) not in (int,float) or not math.isfinite(observed_at)
                    or not grant['input']['created_at']<=observed_at<grant['input']['expires_at']):
                raise InstallConflict('发现授权已到提交期限，未登记过期观察。')
            value={'schema_version':1,'operation_id':plan['id'],'operation_auth':plan['authentication'],'previous':previous,
                'container_id':candidate,'observed_state':state,'grant_id':grant['id'],'grant_auth':grant['authentication'],
                'root_epoch':grant['root_epoch'],'created_at':observed_at}
            doc=_encoded(value).decode()
            if len(doc.encode())>131072:raise InstallConflict('反向发现超过原有界控制预算。')
            auth=o._mac(b'native-discovery',{'document':doc})
            observation=o._mac(b'discovered-native-cid',{'input':step['authentication'],'container_id':candidate,
                'grant':grant['authentication'],'discovery_auth':auth})
            db.execute('INSERT INTO '+TABLE+' VALUES(?,?,?)',[plan['id'],doc,auth])
            db.execute("UPDATE upgrade_compensation_step SET container_id=?,observation_grant=?,observation_auth=? WHERE operation_id=? AND step='database'",
                [candidate,grant['id'],observation,plan['id']])
        self.inspector.inspect_reverse_discovery(execution,candidate_id=candidate)
        return value
