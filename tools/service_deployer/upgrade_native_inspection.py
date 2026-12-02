"""Own fixed readonly native inspection, separate from the interrupted upgrade.

Original logical UUID, steps and full capacity hold never change. Every child
has a new recovery UUID, authenticated intent/CID/receipt and a small separate
grant in the existing ledger. Lost outcomes remain; a new authorized reviewer
can retire only proven inactive readonly work with a separate discovery audit.
This private primitive does not publish, continue, compensate or prove no-commit.
"""
from dataclasses import dataclass,field
import hashlib
import hmac
import json
import os
import sqlite3
from pathlib import Path

from .application_versions import _digest
from .backup_requests import _encoded,_identity
from .capacity import CapacityError,PHASES
from .current_restored_application import RetainedDeploymentComponents
from .execution_resources import directory_identity
from .managed_application_upgrade import ManagedApplicationUpgrade
from .restore_targets import _trusted_root
from .release import NATIVE_STATE_INSPECTION_CAPABILITY
from .secrets_store import DeploymentSecrets
from .state import InstallConflict
from .storage import StorageRegistry,_checked_directory
from .upgrade_job import UpgradeJob
from .upgrade_recovery import UpgradeRecoveryExecution

MB=1024**2


def runtime_root(service):
    result=service._run(['info','--format','{{json .DockerRootDir}}'])
    if not isinstance(result.stdout,bytes) or len(result.stdout)>8192:raise ValueError('无法核对固定Docker元数据盘。')
    value=json.loads(result.stdout)
    if not isinstance(value,str) or not value or any(c in value for c in '\r\n\0'):
        raise ValueError('Docker元数据路径无效。')
    path=Path(value);_checked_directory(path);_trusted_root(path)
    return {'path':str(path),**directory_identity(path)}


@dataclass(frozen=True)
class NativeInspectionEvidence:
    inspection_id:str
    upgrade_id:str
    original_container_id:str
    container_id:str
    job_name:str
    receipt:dict=field(repr=False)
    authentication:str=field(repr=False)

    @property
    def outcome(self):
        return self.receipt['observation']['outcome'] if self.receipt['action']=='inspect-state' else 'committed'

    @property
    def transition_receipt(self):
        return self.receipt['observation']['transition'] if self.receipt['action']=='inspect-state' else self.receipt['transition']

    @property
    def initialization_fingerprint(self):
        return self.receipt['observation']['initialization_fingerprint'] if self.receipt['action']=='inspect-state' else None


@dataclass(frozen=True)
class NativeInspectionResource:
    name:str
    container_id:str
    status:str


class UpgradeNativeInspection:
    TABLE='application_upgrade_native_inspection'
    RETIREMENT='application_upgrade_native_inspection_retirement'

    def __init__(self,queue,*,control_bytes):
        from .application_upgrades import ApplicationUpgradeRequests
        if ((self.TABLE,self.RETIREMENT) not in (
                ('application_upgrade_native_inspection','application_upgrade_native_inspection_retirement'),
                ('application_upgrade_business_inspection','application_upgrade_business_inspection_retirement'))
                or not isinstance(queue,ApplicationUpgradeRequests) or queue.coordinator.capacity is None
                or type(control_bytes) is not int or not MB<=control_bytes<=1024**4):
            raise ValueError('只读原生核对需要原队列、共享账本及私有有界控制预算。')
        self.queue,self.store,self.ledger=queue,queue.store,queue.coordinator.capacity
        self.control_bytes=control_bytes
        with self.store._write() as db:
            db.execute(f'''CREATE TABLE IF NOT EXISTS {self.TABLE}(
                id TEXT PRIMARY KEY,upgrade_id TEXT NOT NULL,document TEXT NOT NULL,authentication TEXT NOT NULL,
                container_id TEXT,observation_auth TEXT,result_doc TEXT,result_auth TEXT,completion_auth TEXT)''')
            db.execute(f'''CREATE TABLE IF NOT EXISTS {self.RETIREMENT}(
                inspection_id TEXT PRIMARY KEY,document TEXT NOT NULL,authentication TEXT NOT NULL)''')

    @staticmethod
    def _require_root():
        if os.name!='posix' or os.geteuid()!=0:raise ValueError('固定原生核对仅由Linux部署管理员执行。')

    def _mac(self,purpose,value):return self.queue._mac(b'upgrade-native-inspection-'+purpose+b'-v1\0',value)

    def _identity(self,execution):return execution.row['id']

    def _creator_id(self,row):return row['id']

    def _original_step(self,execution):return execution.step('database')

    def _input(self,value,execution):return value

    def _runtime_root(self,driver):return runtime_root(driver)

    def _authority_boundary(self,execution):
        """Fresh Root authorization without a Root writer under host ledger."""
        execution.permit.check(self.store)
        db=sqlite3.connect(self.store.path.as_uri()+'?mode=ro',uri=True,timeout=3)
        try:
            db.row_factory=sqlite3.Row;db.execute('PRAGMA query_only=ON');db.execute('BEGIN')
            execution._current(db)
        finally:db.close()

    def _evidence(self,row,receipt):
        return NativeInspectionEvidence(row['id'],row['upgrade_id'],row['input']['original_container_id'],
            row['container_id'],row['input']['job_name'],receipt,row['result_auth'])

    def _authenticated(self,raw):
        if raw is None:raise InstallConflict('原核对子任务记录不存在。')
        row=dict(raw)
        if (not isinstance(row['document'],str) or len(row['document'].encode())>65536
                or not hmac.compare_digest(row['authentication'],self._mac(b'input',{'document':row['document']}))):
            raise InstallConflict('原核对子任务意图无法认证。')
        value=json.loads(row['document']);row['input']=value
        if (value.get('schema_version')!=1 or row['id']!=value.get('recovery_id')
                or row['upgrade_id']!=value.get('upgrade_id') or row['id']==row['upgrade_id']):
            raise InstallConflict('只读核对与原升级身份不能混用。')
        if row['container_id'] is not None:
            if not _digest(row['container_id']) or not hmac.compare_digest(row['observation_auth'] or '',
                    self._mac(b'cid',{'input':row['authentication'],'container_id':row['container_id']})):
                raise InstallConflict('原核对容器观察无法认证。')
        elif row['observation_auth'] is not None:raise InstallConflict('原核对容器观察不完整。')
        if row['result_doc'] is not None:
            if (row['container_id'] is None or not hmac.compare_digest(row['result_auth'] or '',self._mac(b'result',
                    {'input':row['authentication'],'container_id':row['container_id'],'result_doc':row['result_doc']}))):
                raise InstallConflict('原核对原生回执无法认证。')
        elif row['result_auth'] is not None:raise InstallConflict('原核对完成记录不完整。')
        if row['completion_auth'] is not None and (row['result_auth'] is None or not hmac.compare_digest(
                row['completion_auth'],self._mac(b'capacity-complete',{'input':row['authentication'],'result':row['result_auth']}))):
            raise InstallConflict('原核对容量完成记录无法认证。')
        return row

    def _record(self,identity):
        with self.store._write() as db:
            return self._authenticated(db.execute(f'SELECT * FROM {self.TABLE} WHERE id=?',[_identity(identity)]).fetchone())

    def resource_ids(self,execution):
        """Authenticated candidate IDs, before resolving the physical context.

        These are not a completed-resource proof or execution authority. The
        caller must still run resources() against the resolved original
        contracts, ledger and complete physical inventory. In particular an
        unresolved child is retained here rather than silently omitted.
        """
        if not isinstance(execution,UpgradeRecoveryExecution) or execution.requests.queue is not self.queue:
            raise ValueError('原核对清单需要同一恢复授权。')
        parent=execution.check();step=self._original_step(execution)
        transition_hash=hashlib.sha256(execution.transition.document()).hexdigest()
        with self.store._write() as db:
            records=db.execute(f'SELECT * FROM {self.TABLE} WHERE upgrade_id=? ORDER BY id',
                [parent['id']]).fetchall()
            if len(records)>64:raise InstallConflict('原核对子任务过多，须先按原记录维护。')
            result=[]
            for raw in records:
                row=self._authenticated(raw);value=row['input']
                if (step is None or step['container_id'] is None or value['upgrade_hash']!=parent['input_hash']
                        or value['original_step_hash']!=step['contract_hash']
                        or value['original_container_id']!=step['container_id']
                        or value['transition_hash']!=transition_hash):
                    raise InstallConflict('原核对清单不属于此原转换。')
                creator=execution.requests._authenticated(db.execute(
                    'SELECT * FROM application_upgrade_recovery WHERE id=?',[self._creator_id(row)]).fetchone())
                if (creator['input_hash']!=value['recovery_hash'] or creator['upgrade_id']!=parent['id']
                        or value['recovery_epoch']>creator['epoch']):
                    raise InstallConflict('原核对清单的执行授权不一致。')
                retired=self._retirement(db,row)
                identity=row['container_id'] or (retired or {}).get('observed_container_id')
                if identity is not None:result.append(identity)
        if len(result)!=len(set(result)) or any(not _digest(identity) for identity in result):
            raise InstallConflict('原核对清单有未知或重复CID。')
        execution.check()
        return tuple(sorted(result))

    def _retirement(self,db,row):
        raw=db.execute(f'SELECT * FROM {self.RETIREMENT} WHERE inspection_id=?',[row['id']]).fetchone()
        if raw is None:return None
        value=json.loads(raw['document'])
        if (not hmac.compare_digest(raw['authentication'],self._mac(b'retirement',{'document':raw['document']}))
                or value.get('input')!=row['authentication'] or value.get('inspection_id')!=row['id']):
            raise InstallConflict('原核对处置审计无法认证。')
        return value

    @staticmethod
    def _budget(control):
        return {p:({'control':{'bytes':control,'inodes':128},'ledger':{'bytes':8*MB,'inodes':128}}
            if p=='provision' else {}) for p in PHASES}

    def _parts(self,execution,context,registry):
        self._require_root()
        if (not isinstance(execution,UpgradeRecoveryExecution) or execution.requests.queue is not self.queue
                or not isinstance(context,RetainedDeploymentComponents) or not isinstance(registry,StorageRegistry)
                or registry.roots.get('control')!=self.store.root or registry.roots.get('ledger')!=self.ledger.root):
            raise ValueError('只读原生核对缺少同一恢复授权、保留上下文或计费根。')
        parent=execution.check();old=execution.original
        if context.version!=old or registry.target_instance!=old.deployment_id:
            raise InstallConflict('只读核对不能换用另一原实例。')
        step=execution.step('database')
        if step is None or step['container_id'] is None or step['result'] is not None:
            raise InstallConflict('只核对已登记且尚缺原生结果的原转换子任务。')
        transition=execution.transition
        release,runtime=self.queue.catalog.driver(execution.approval)
        driver=ManagedApplicationUpgrade._service(context.service,release,runtime)
        driver._validate_image();driver._validate_network()
        saved=DeploymentSecrets(self.store,self.queue.coordinator.key).get('application-upgrade-env:'+parent['id'])
        expected={'runtime':{**context.environments['runtime'],'CONVERSATIONS_RELEASE_DIGEST':execution.approval.to_release},
            'migration':{**context.environments['migration'],'CONVERSATIONS_RELEASE_DIGEST':release.digest}}
        if saved!=expected:raise InstallConflict('原转换私有环境或分离角色已变化。')
        original=UpgradeJob(driver,transition);original.environment=dict(saved['migration'])
        observed=original.inspected_terminal()
        if (observed['Id']!=step['container_id'] or step['contract']!={'name':original.name,'image_id':driver.image,
                'transition_hash':hashlib.sha256(transition.document()).hexdigest()}):
            raise InstallConflict('原转换子任务合同或终态CID不同。')
        device=self._runtime_root(driver)
        if (set(device)!={'path','device','inode','mount_id'} or type(device['device']) is not int
                or device['device']!=registry.discover('control').device):
            raise CapacityError('Docker元数据盘未计入批准控制预算，未创建核对子任务。')
        execution.check()
        return parent,step,transition,driver,saved['migration'],device

    def _job(self,driver,transition,environment,identity):
        state=NATIVE_STATE_INSPECTION_CAPABILITY in driver.release.capabilities
        job=UpgradeJob(driver,transition,inspect=True,inspection_id=identity,**({'inspect_state':True} if state else {}))
        job.environment=dict(environment)
        return job

    def _bound(self,row,execution,parts,registry):
        parent,step,transition,driver,environment,device=parts;value=row['input']
        if (value['upgrade_id']!=parent['id'] or value['upgrade_hash']!=parent['input_hash']
                or value['original_step_hash']!=step['contract_hash'] or value['original_container_id']!=step['container_id']
                or value['transition_hash']!=hashlib.sha256(transition.document()).hexdigest()
                or value['image_id']!=driver.image or value['environment_hash']!=self._mac(b'environment',environment)
                or value['runtime_root']!=device or self.ledger._plan(registry,value['budget'])!=value['plan']):
            raise InstallConflict('原核对子任务不属于当前授权的原转换或物理计费根。')
        with self.store._write() as db:
            original=execution.requests._authenticated(db.execute('SELECT * FROM application_upgrade_recovery WHERE id=?',[self._creator_id(row)]).fetchone())
        if (original['input_hash']!=value['recovery_hash'] or original['upgrade_id']!=parent['id']
                or value['recovery_epoch']>original['epoch']):
            raise InstallConflict('原核对子任务的新旧执行授权不一致。')
        job=self._job(driver,transition,environment,row['id'])
        if value['job_name']!=job.name:raise InstallConflict('只读子任务名称不是该独立代次。')
        return job,original

    def _claim(self,row,registry):
        with self.ledger._write() as db:
            self.ledger._metadata(db)
            raw=db.execute('SELECT * FROM capacity_claim WHERE operation_id=?',[row['id']]).fetchone()
            if raw is None:return None
            value=dict(raw)
            if (value['instance_id']!=registry.target_instance or value['epoch']!=row['input']['recovery_epoch']
                    or json.loads(value['plan'])!=row['input']['plan']
                    or hashlib.sha256(value['plan'].encode()).hexdigest()!=value['fingerprint']):
                raise CapacityError('只读核对子任务的原容量计划已变化。')
            return value

    def _audit(self,execution,row,identity,*,kind):
        with self.store._write() as db:
            execution._current(db)
            current=self._authenticated(db.execute(f'SELECT * FROM {self.TABLE} WHERE id=?',[row['id']]).fetchone())
            if current!=row:raise InstallConflict('处置期间原核对记录发生变化。')
            existing=self._retirement(db,row)
            if existing is not None:return existing
            value={'inspection_id':row['id'],'input':row['authentication'],'review_id':execution.row['id'],
                'actor_hash':execution.row['actor_hash'],'session_hash':execution.row['session_hash'],
                'observed_container_id':identity,'kind':kind,'native_receipt_verified':row['result_doc'] is not None}
            document=_encoded(value).decode()
            db.execute(f'INSERT INTO {self.RETIREMENT} VALUES(?,?,?)',
                [row['id'],document,self._mac(b'retirement',{'document':document})])
            return value

    @staticmethod
    def _inactive(job):
        try:actual=job.inspected(allow_created=True)
        except ValueError:actual=job.inspected_terminal()
        state=actual['State']
        if (state['Running'] is not False or state['Status'] not in ('created','exited')
                or (state['Status']=='created' and (state.get('StartedAt')!='0001-01-01T00:00:00Z'
                    or actual.get('RestartCount')!=0))):
            raise InstallConflict('只读核对子任务尚未证明不再执行。')
        return actual

    def run(self,execution,context,registry):
        parts=self._parts(execution,context,registry);parent,step,transition,driver,environment,device=parts
        identity=self._identity(execution)
        with self.store._write() as db:
            execution._current(db)
            own=db.execute(f'SELECT * FROM {self.TABLE} WHERE id=?',[identity]).fetchone()
            count=db.execute(f'SELECT count(*) FROM {self.TABLE} WHERE upgrade_id=?',[parent['id']]).fetchone()[0]
        if own is not None:return self.read(execution,context,registry,identity)
        if count>=64:raise InstallConflict('原核对子任务已达有界数量，未另建子任务。')
        # A Root completion/retirement audit alone is insufficient. Verify the
        # original ledger and all retained children before reserving/creating.
        self.resources(execution,context,registry)
        job=self._job(driver,transition,environment,identity)
        if job._inspect(job.name) is not None:raise InstallConflict('该新核对名称已有未知资源，未接管或重启。')
        budget=self._budget(self.control_bytes);plan=self.ledger._plan(registry,budget)
        value={'schema_version':1,'recovery_id':identity,'recovery_hash':execution.row['input_hash'],
            'recovery_epoch':execution.row['epoch'],'upgrade_id':parent['id'],'upgrade_hash':parent['input_hash'],
            'original_step_hash':step['contract_hash'],'original_container_id':step['container_id'],
            'transition_hash':hashlib.sha256(transition.document()).hexdigest(),'job_name':job.name,'image_id':driver.image,
            'environment_hash':self._mac(b'environment',environment),'runtime_root':device,'budget':budget,'plan':plan}
        value=self._input(value,execution)
        document=_encoded(value).decode();auth=self._mac(b'input',{'document':document})
        with self.store._write() as db:
            execution._current(db)
            db.execute(f'INSERT INTO {self.TABLE}(id,upgrade_id,document,authentication) VALUES(?,?,?,?)',
                [identity,parent['id'],document,auth])
        row=self._record(identity);token=self._mac(b'capacity-token',{'input':auth})
        try:grant=self.ledger.reserve(registry,identity,value['recovery_epoch'],token,budget)
        except CapacityError:
            if self._claim(row,registry) is None and job._inspect(job.name) is None:
                self._audit(execution,row,None,kind='not_started_no_grant')
            raise
        def current():
            execution.check();self.ledger.check(grant,registry)
            if self._runtime_root(driver)!=device:raise CapacityError('核对期间Docker元数据盘发生变化。')
        current()
        def created(container_id):
            current()
            if not _digest(container_id):raise ValueError('新核对子任务没有返回精确CID。')
            with self.store._write() as db:
                execution._current(db)
                actual=self._authenticated(db.execute(f'SELECT * FROM {self.TABLE} WHERE id=?',[identity]).fetchone())
                if actual['container_id'] is not None:raise InstallConflict('原核对CID不能覆盖。')
                db.execute(f'UPDATE {self.TABLE} SET container_id=?,observation_auth=? WHERE id=?',
                    [container_id,self._mac(b'cid',{'input':auth,'container_id':container_id}),identity])
            current()
        receipt=job.receipt(job.run(environment,on_created=created));current()
        row=self._record(identity);actual=job.inspected()
        if actual['Id']!=row['container_id']:raise InstallConflict('原核对子任务完成CID不同。')
        result=_encoded(receipt).decode();result_auth=self._mac(b'result',{'input':auth,'container_id':row['container_id'],'result_doc':result})
        with self.store._write() as db:
            execution._current(db)
            db.execute(f'UPDATE {self.TABLE} SET result_doc=?,result_auth=? WHERE id=?',
                [result,result_auth,identity])
        execution.check();self.ledger.complete(grant,registry,check_current=lambda:self._authority_boundary(execution))
        with self.store._write() as db:
            execution._current(db)
            db.execute(f'UPDATE {self.TABLE} SET completion_auth=? WHERE id=?',
                [self._mac(b'capacity-complete',{'input':auth,'result':result_auth}),identity])
        return self.read(execution,context,registry,identity)

    def read(self,execution,context,registry,inspection_id):
        parts=self._parts(execution,context,registry);row=self._record(inspection_id)
        job,_=self._bound(row,execution,parts,registry)
        with self.store._write() as db:closed=row['completion_auth'] is not None or self._retirement(db,row) is not None
        if row['result_doc'] is None or not closed or not self.ledger.completed(row['id'],registry.target_instance,
                epoch=row['input']['recovery_epoch']):raise InstallConflict('原核对结果或自己的容量维护尚未完成。')
        actual=job.inspected();receipt=job.receipt(json.loads(row['result_doc']))
        if actual['Id']!=row['container_id']:raise InstallConflict('原只读完成子任务CID已变化。')
        execution.check()
        return self._evidence(row,receipt)

    def resources(self,execution,context,registry):
        """Every retained readonly child, including separate discovery audits."""
        parts=self._parts(execution,context,registry)
        with self.store._write() as db:
            rows=[self._authenticated(r) for r in db.execute(
                f'SELECT * FROM {self.TABLE} WHERE upgrade_id=? ORDER BY id',[parts[0]['id']])]
            if len(rows)>64:raise InstallConflict('原核对子任务过多，须先按原记录维护。')
            records=[(r,self._retirement(db,r)) for r in rows]
        result=[]
        for row,retired in records:
            job,_=self._bound(row,execution,parts,registry)
            if row['completion_auth'] is None and retired is None:
                raise InstallConflict('原只读核对子任务还有未知执行或容量状态。')
            claim=self._claim(row,registry)
            if claim is not None and (claim['state']!='finished' or claim['cursor']!=len(PHASES)):
                raise InstallConflict('原只读核对子任务的容量尚未结束。')
            expected=row['container_id'] or (retired or {}).get('observed_container_id')
            if expected is None:
                if (job._inspect(job.name) is not None or row['result_doc'] is not None
                        or (claim is not None and (retired or {}).get('kind')!='not_started_no_child')):
                    raise InstallConflict('未执行核对的记录与实际资源不同。')
                continue
            if claim is None:raise InstallConflict('原已处置只读资源缺少容量记录。')
            actual=self._inactive(job)
            if actual['Id']!=expected:raise InstallConflict('原保留核对子任务CID不同。')
            result.append(NativeInspectionResource(job.name,expected,actual['State']['Status']))
        execution.check()
        return tuple(result)

    def retire(self,execution,context,registry,inspection_id,*,confirmation):
        if confirmation!='RETIRE READONLY INSPECTION' or inspection_id==self._identity(execution):
            raise ValueError('须由新授权明确处置另一个原只读核对子任务。')
        parts=self._parts(execution,context,registry);row=self._record(inspection_id)
        job,creator=self._bound(row,execution,parts,registry)
        if creator['status'] in ('queued','running') or creator['token_hash'] is not None:
            raise InstallConflict('原只读执行者尚未失效，不能处置。')
        claim=self._claim(row,registry);actual=job._inspect(job.name)
        identity=None
        if actual is not None:
            actual=self._inactive(job);identity=actual['Id']
            if not _digest(identity) or (row['container_id'] is not None and identity!=row['container_id']):
                raise InstallConflict('原只读子任务的实际或已记录CID不符。')
            if claim is None:raise InstallConflict('有实际核对子任务但缺原容量记录，保留未知现场。')
        elif row['container_id'] is not None or row['result_doc'] is not None:
            raise InstallConflict('原已记录核对子任务消失，不伪造完成。')
        if claim is not None:
            execution.check()
            self.ledger.complete_verified(registry,row['id'],row['input']['recovery_epoch'],row['input']['budget'],
                check_current=lambda:self._authority_boundary(execution))
        execution.check()
        return self._audit(execution,row,identity,kind='inactive_readonly' if identity else 'not_started_no_child')
