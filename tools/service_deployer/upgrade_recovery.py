"""Fresh authority for distinct inspection and original continuation actions.

Admission/readback are bounded journal operations; physical IO belongs to a
privately configured inspector under the existing OS-leased coordinator.
Inspection alone cannot write. Explicit continuation has a separate signed
action and private executor; it retains the original input and resource trail.
"""
from dataclasses import asdict,dataclass
import hashlib
import hmac
import json
import logging
import secrets
import sqlite3
import time
import traceback
import uuid

from .application_versions import ApplicationVersion
from .backup_requests import BackupRequests,_encoded,_identity
from .state import InstallConflict
from .upgrade_catalog import parse_approval
from .upgrade_contract import ReleaseTransition


STEPS=('backup','business_close','old_application','business_pause','database','new_application')
_INPUT=('id','key_hash','upgrade_id','deployment_id','upgrade_hash','expected_epoch',
    'maintenance_epoch','expected_head','snapshot_hash','action','actor_hash','session_hash','created_at','expires_at')
ADMISSION_SECONDS=300
CONTINUATION_SECONDS=1800


@dataclass(frozen=True)
class UpgradeRecoveryDecision:
    stage:str
    resources_verified:bool
    reason:str
    observation:object=None

    def document(self,execution=None):
        if self.resources_verified is True:
            from .upgrade_resources import UpgradePhaseObservation,PHASES
            value=self.observation
            if (not isinstance(execution,UpgradeRecoveryExecution) or type(value) is not UpgradePhaseObservation
                    or self.stage not in PHASES[1:] or value.phase!=self.stage or self.reason!='original_phase_verified'):
                raise ValueError('已核对阶段需要精确原任务的实际阶段观察。')
            execution.check();old=execution.original
            extras=execution.inspection_resources()
            ids=tuple(sorted(r.container_id for r in extras))
            if value.inspection_ids!=ids:raise ValueError('阶段观察缺少原只读核对子任务的认证清单。')
            from .retained_upgrades import retained_resource_ids
            retained=retained_resource_ids(execution.requests.queue.coordinator,old)
            if value.retained_ids!=retained or set(ids)&set(retained):
                raise ValueError('阶段观察缺少已发布原历史的认证清单，或重复计算资源。')
            resources=3+(old.restore_id is not None)+(self.stage in PHASES[3:])+(self.stage in PHASES[5:])+len(ids)+len(retained)
            resources+=sum(execution.step(name) is not None for name in ('business_close','business_pause'))
            epoch=old.pg_epoch+(self.stage in PHASES[4:])
            step=execution.step('new_application')
            application_id=(step['container_id'] or getattr(execution,'_discovered_application',None)) if step else None
            if (value.application_id!=application_id or (self.stage in PHASES[5:] and (
                    not isinstance(application_id,str) or len(application_id)!=64
                    or any(c not in '0123456789abcdef' for c in application_id)))
                    or (self.stage not in PHASES[5:] and application_id is not None)):
                raise ValueError('阶段观察没有绑定实际应用CID或独立发现。')
            if (value.head_fingerprint!=execution.row['expected_head'] or value.old_application_id!=old.container_id
                    or type(value.native_epoch) is not int or value.native_epoch!=epoch
                    or type(value.resources) is not int or value.resources!=resources
                    or not isinstance(value.database_id,str) or len(value.database_id)!=64
                    or any(c not in '0123456789abcdef' for c in value.database_id)):
                raise ValueError('阶段观察没有绑定同一原head/CID/native代次和完整资源数。')
            return {'stage':self.stage,'resources_verified':True,'reason':self.reason,
                'observation':asdict(value),'next_action':'review-continuation'}
        # An unproved decision still never authorizes a resource operation.
        if (self.stage!='resource_observation_required' or self.resources_verified is not False
                or self.observation is not None
                or self.reason not in ('physical_inspector_required','original_receipt_required','original_resources_unknown')):
            raise ValueError('原升级核对尚缺实际资源凭据，不能推断可继续或已完成。')
        return {'stage':self.stage,'resources_verified':False,'reason':self.reason,'next_action':'inspect-original'}


class UpgradeRecoveryRequests:
    def __init__(self,queue,*,inspector=None):
        from .application_upgrades import ApplicationUpgradeRequests
        if not isinstance(queue,ApplicationUpgradeRequests) or (inspector is not None and not callable(inspector)):
            raise ValueError('原任务恢复需要既有升级队列和私有核对器。')
        self.queue,self.store,self.inspector=queue,queue.store,inspector
        self._continuation=None
        with self.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS application_upgrade_recovery(
                id TEXT PRIMARY KEY,key_hash TEXT NOT NULL UNIQUE,upgrade_id TEXT NOT NULL,
                deployment_id TEXT NOT NULL,upgrade_hash TEXT NOT NULL,expected_epoch INTEGER NOT NULL,
                maintenance_epoch INTEGER NOT NULL,expected_head TEXT NOT NULL,snapshot_hash TEXT NOT NULL,
                action TEXT NOT NULL,actor_hash TEXT NOT NULL,session_hash TEXT NOT NULL,
                created_at REAL NOT NULL,expires_at REAL NOT NULL,input_hash TEXT NOT NULL,
                status TEXT NOT NULL,epoch INTEGER NOT NULL DEFAULT 0,token_hash TEXT,
                error_code TEXT NOT NULL DEFAULT '',result_doc TEXT,result_hash TEXT,updated_at REAL NOT NULL)''')
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_active_upgrade_recovery ON application_upgrade_recovery(upgrade_id) WHERE status IN ('queued','running')")

    def _hash(self,row):
        return self.queue._mac(b'application-upgrade-recovery-input-v1\0',{key:row[key] for key in _INPUT})

    def _authenticated(self,row):
        if row is None:raise InstallConflict('原升级恢复核对记录不存在。')
        row=dict(row)
        if (not hmac.compare_digest(row['input_hash'],self._hash(row)) or row['action'] not in ('inspect-original','continue-original')
                or row['status'] not in ('queued','running','succeeded','failed','needs_recovery')):
            raise InstallConflict('原升级恢复授权无法认证。')
        return row

    @property
    def continuation(self):return self._continuation

    @continuation.setter
    def continuation(self,value):
        from .upgrade_continuation import UpgradeContinuation
        if value is not None and (not isinstance(value,UpgradeContinuation) or value.queue is not self.queue):
            raise ValueError('原任务续行只能使用同一私有固定执行器。')
        self._continuation=value

    def _record(self,identity):
        with self.store._write() as db:
            return self._authenticated(db.execute('SELECT * FROM application_upgrade_recovery WHERE id=?',[_identity(identity)]).fetchone())

    def _parent(self,db,identity,deployment,actor,session,*,write=False):
        BackupRequests._bindings(actor,session);q=self.queue
        parent=q._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[_identity(identity)]).fetchone())
        if parent['deployment_id']!=deployment:raise InstallConflict('原升级不属于此部署。')
        head=q._head(db,deployment);version=ApplicationVersion(**head['version'])
        q.authorize(db,version,actor,session,write=write)
        return parent,head,version

    def _state(self,db,identity,deployment,actor,session):
        from .application_upgrades import authenticated_upgrade_step
        parent,head,version=self._parent(db,identity,deployment,actor,session,write=True)
        if (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='upgrade_compensation_grant'").fetchone()
                and db.execute("SELECT 1 FROM upgrade_compensation_grant WHERE original_id=? AND status IN ('queued','running')",[identity]).fetchone()):
            raise InstallConflict('此原升级已有待执行补偿授权，不能同时领取另一恢复动作。')
        if (parent['status']!='needs_recovery' or parent['token_hash'] is not None or parent['root_epoch'] is None
                or parent['phase']!='inspection_required' or head['fingerprint']!=parent['expected_head']):
            raise InstallConflict('原升级已不在中断核对边界。')
        root=db.execute('SELECT * FROM maintenance_operation WHERE id=?',[version.restore_id or parent['id']]).fetchone()
        if (root is None or root['kind']!=('restore' if version.restore_id else 'upgrade')
                or root['state']!='needs_recovery' or root['phase']!='upgrade_inspect_required'
                or root['token_hash'] is not None or root['epoch']<parent['root_epoch']):
            raise InstallConflict('原维护状态不能授予恢复核对。')
        names=[row['step'] for row in db.execute('SELECT step FROM application_upgrade_step WHERE request_id=? ORDER BY step',[parent['id']])]
        if any(name not in STEPS for name in names):raise InstallConflict('原升级含未知资源意图。')
        steps={name:authenticated_upgrade_step(self.queue,db,parent,name) for name in names}
        sealed=None
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deployment_secret'").fetchone():
            secret=db.execute('SELECT sealed FROM deployment_secret WHERE label=?',['application-upgrade-env:'+parent['id']]).fetchone()
            if secret is not None:sealed=hashlib.sha256(bytes(secret['sealed'])).hexdigest()
        snapshot=self.queue._mac(b'application-upgrade-recovery-snapshot-v1\0',
            {'parent':parent,'head':head,'root':dict(root),'steps':steps,'sealed_environment':sealed})
        return parent,version,dict(root),snapshot

    def _public(self,row,parent,actor,session):
        row=self._authenticated(row)
        if parent['input_hash']!=row['upgrade_hash']:raise InstallConflict('原升级合同已变化，不能替换核对来源。')
        result=None
        if row['result_doc'] is not None:
            if not hmac.compare_digest(row['result_hash'] or '',self.queue._mac(b'application-upgrade-recovery-result-v1\0',
                    {'input_hash':row['input_hash'],'result_doc':row['result_doc']})):
                raise InstallConflict('原升级恢复核对结果无法认证。')
            result=json.loads(row['result_doc'])
        if (row['status']=='succeeded')!=(result is not None):raise InstallConflict('核对状态与完成记录不符。')
        return {key:row[key] for key in ('id','upgrade_id','deployment_id','expected_epoch','maintenance_epoch',
            'expected_head','action','status','epoch','error_code','created_at','expires_at','updated_at')}|{
                'result':result,'origin_current_session':(actor,session)==(row['actor_hash'],row['session_hash'])}

    def record(self,identity,deployment_id,*,actor_digest,session_digest):
        with self.store._write() as db:
            row=self._authenticated(db.execute('SELECT * FROM application_upgrade_recovery WHERE id=?',[_identity(identity)]).fetchone())
            if row['deployment_id']!=deployment_id:raise InstallConflict('核对记录不属于此部署。')
            parent,_,_=self._parent(db,row['upgrade_id'],deployment_id,actor_digest,session_digest)
        return self._public(row,parent,actor_digest,session_digest)

    def get(self,identity,*,actor_digest,session_digest):
        row=self._record(identity)
        if (actor_digest,session_digest)!=(row['actor_hash'],row['session_hash']):
            raise InstallConflict('恢复请求属于另一授权会话；请通过部署历史读取。')
        return self.record(identity,row['deployment_id'],actor_digest=actor_digest,session_digest=session_digest)

    def by_key(self,request_key,*,actor_digest,session_digest):
        BackupRequests._bindings(actor_digest,session_digest);key=BackupRequests._key(request_key)
        with self.store._write() as db:
            row=db.execute('SELECT id FROM application_upgrade_recovery WHERE key_hash=?',[key]).fetchone()
        return self.get(row['id'],actor_digest=actor_digest,session_digest=session_digest) if row else None

    def latest(self,upgrade_id,deployment_id,*,actor_digest,session_digest):
        with self.store._write() as db:
            self._parent(db,upgrade_id,deployment_id,actor_digest,session_digest)
            row=db.execute('SELECT id FROM application_upgrade_recovery WHERE upgrade_id=? ORDER BY rowid DESC LIMIT 1',
                [_identity(upgrade_id)]).fetchone()
        return self.record(row['id'],deployment_id,actor_digest=actor_digest,session_digest=session_digest) if row else None

    def capability(self,upgrade_id,deployment_id,*,actor_digest,session_digest):
        with self.store._write() as db:
            parent,_,_=self._parent(db,upgrade_id,deployment_id,actor_digest,session_digest,write=True)
            if self.inspector is None:return {'supported':False,'asynchronous':True,'reason':'physical_inspector_unavailable'}
            try:self._state(db,upgrade_id,deployment_id,actor_digest,session_digest)
            except InstallConflict:return {'supported':False,'asynchronous':True,'reason':'original_state_changed'}
        return {'supported':True,'asynchronous':True,'action':'inspect-original','expected_epoch':parent['epoch'],
            'actions':['inspect-original']+(['continue-original'] if self.continuation is not None else [])}

    def submit(self,request_key,upgrade_id,deployment_id,expected_epoch,*,actor_digest,session_digest,confirmation,action='inspect-original'):
        confirmations={'inspect-original':'INSPECT ORIGINAL UPGRADE','continue-original':'CONTINUE ORIGINAL UPGRADE'}
        if action not in confirmations or confirmation!=confirmations[action] or type(expected_epoch) is not int or expected_epoch<1:
            raise ValueError('必须明确确认核对原升级和精确原任务代次。')
        BackupRequests._bindings(actor_digest,session_digest);upgrade_id=_identity(upgrade_id)
        key=BackupRequests._key(request_key)
        def matching(previous):
            if (previous['upgrade_id'],previous['deployment_id'],previous['expected_epoch'],previous['action'])!=(upgrade_id,deployment_id,expected_epoch,action):
                raise InstallConflict('恢复key已绑定其他原任务、部署或代次。')
            return previous
        previous=self.by_key(request_key,actor_digest=actor_digest,session_digest=session_digest)
        if previous is not None:return matching(previous)
        if self.inspector is None:raise InstallConflict('尚未配置原升级实际核对器。')
        if action=='continue-original' and self.continuation is None:raise InstallConflict('原升级写入续行尚未装配。')
        now=float(time.time());identity=str(uuid.uuid4())
        try:
            with self.store._write() as db:
                parent,version,root,snapshot=self._state(db,upgrade_id,deployment_id,actor_digest,session_digest)
                if parent['epoch']!=expected_epoch:raise InstallConflict('原任务执行代次已变化。')
                if self.queue.authority is not None:
                    authority=self.queue.authority
                    if action=='continue-original':
                        authority.bind_operation(db,version,actor_digest,session_digest,upgrade_id,
                            action='continue',target_release=parent['target_release'],original_id=upgrade_id)
                    else:
                        authority.require_intent(db,version,actor_digest,session_digest,
                            action='inspect',target_release=parent['target_release'],original_id=upgrade_id)
                row={'id':identity,'key_hash':key,'upgrade_id':upgrade_id,'deployment_id':deployment_id,
                    'upgrade_hash':parent['input_hash'],'expected_epoch':expected_epoch,'maintenance_epoch':root['epoch'],
                    'expected_head':parent['expected_head'],'snapshot_hash':snapshot,'action':action,
                    'actor_hash':actor_digest,'session_hash':session_digest,'created_at':now,
                    'expires_at':now+(CONTINUATION_SECONDS if action=='continue-original' else ADMISSION_SECONDS)}
                db.execute('INSERT INTO application_upgrade_recovery ('+','.join(_INPUT)+',input_hash,status,updated_at) VALUES('
                    +','.join('?' for _ in _INPUT)+",?,'queued',?)",[row[k] for k in _INPUT]+[self._hash(row),now])
        except sqlite3.IntegrityError:
            previous=self.by_key(request_key,actor_digest=actor_digest,session_digest=session_digest)
            if previous is not None:return matching(previous)
            raise InstallConflict('已有同原升级的恢复核对，请先查回原记录。') from None
        return self.get(identity,actor_digest=actor_digest,session_digest=session_digest)

    def _authority(self,db,row,token):
        actual=self._authenticated(db.execute('SELECT * FROM application_upgrade_recovery WHERE id=?',[row['id']]).fetchone())
        if (actual['status']!='running' or actual['epoch']!=row['epoch'] or actual['input_hash']!=row['input_hash']
                or not hmac.compare_digest(actual['token_hash'] or '',hashlib.sha256(token.encode()).hexdigest())):
            raise InstallConflict('原恢复worker已失效，不能写入结果。')

    def run_next(self):
        if self.inspector is None:return None
        with self.queue.coordinator.exclusive_operation() as permit:
            with self.store._write() as db:
                raw=db.execute("SELECT * FROM application_upgrade_recovery WHERE status='queued' ORDER BY rowid LIMIT 1").fetchone()
                if raw is None:return None
                row=self._authenticated(raw);token=secrets.token_urlsafe(32)
                db.execute("UPDATE application_upgrade_recovery SET status='running',epoch=epoch+1,token_hash=?,updated_at=? WHERE id=?",
                    [hashlib.sha256(token.encode()).hexdigest(),time.time(),row['id']])
                row=self._authenticated(db.execute('SELECT * FROM application_upgrade_recovery WHERE id=?',[row['id']]).fetchone())
            execution=UpgradeRecoveryExecution(self,row,token,permit);error='original_inspection_required'
            try:
                now=time.time()
                # Queue authority remains short. Once claimed, the signed
                # write action has a separate fixed execution deadline, never
                # renewed, so verification cannot expire halfway through a
                # healthy multi-stage upgrade on the supported slow platform.
                if min(row['expires_at'],row['created_at']+ADMISSION_SECONDS)<=now:
                    error='request_expired';raise InstallConflict('原恢复授权已过期。')
                execution.check();decision=self.inspector(execution)
                if type(decision) is not UpgradeRecoveryDecision:raise ValueError('原任务核对必须返回有界决策。')
                if row['action']=='continue-original':
                    decision.document(execution)
                    if self.continuation is None:raise InstallConflict('原任务写入续行执行器不可用。')
                    return self.continuation.execute(execution,decision)
                result={**decision.document(execution),'original_id':row['upgrade_id'],'deployment_id':row['deployment_id'],
                    'head_fingerprint':row['expected_head'],'original_epoch':row['expected_epoch'],'maintenance_epoch':row['maintenance_epoch']}
                document=_encoded(result).decode()
                with self.store._write() as db:
                    execution._current(db)
                    digest=self.queue._mac(b'application-upgrade-recovery-result-v1\0',{'input_hash':row['input_hash'],'result_doc':document})
                    db.execute("UPDATE application_upgrade_recovery SET status='succeeded',token_hash=NULL,error_code='',result_doc=?,result_hash=?,updated_at=? WHERE id=?",
                        [document,digest,time.time(),row['id']])
            except Exception as failure:
                # Never log the exception message, arguments, locals, command
                # line or traceback source: they can contain private inputs.
                # A fixed code location is enough to diagnose a failed gate.
                frames=[frame for frame in traceback.extract_tb(failure.__traceback__)
                    if '/service_deployer/' in frame.filename.replace('\\','/')]
                origin=frames[-1] if frames else None
                kind=type(failure).__name__
                if len(kind)>80 or not kind.isascii() or not kind.replace('_','').isalnum():kind='operation_error'
                logging.getLogger(__name__).warning('Recovery %s failed: %s at %s:%s',row['id'],kind,
                    origin.filename.replace('\\','/').rsplit('/',1)[-1] if origin else 'unknown',origin.lineno if origin else 0)
                with self.store._write() as db:
                    if row['action']=='continue-original' and self.continuation is not None:
                        self.continuation.abort(db,row)
                    db.execute("""UPDATE application_upgrade_recovery SET status='failed',token_hash=NULL,error_code=?,updated_at=?
                        WHERE id=? AND status='running' AND epoch=? AND token_hash=?""",
                        [error,time.time(),row['id'],row['epoch'],hashlib.sha256(token.encode()).hexdigest()])
            # Worker-only output; public read methods independently re-authorize.
            return self._public(self._record(row['id']),self.queue._record(row['upgrade_id']),row['actor_hash'],row['session_hash'])

    def interrupt_running(self):
        with self.store._write() as db:
            if self.continuation is not None:
                for row in db.execute("SELECT * FROM application_upgrade_recovery WHERE status='running' AND action='continue-original'").fetchall():
                    self.continuation.abort(db,self._authenticated(row))
            return db.execute("""UPDATE application_upgrade_recovery SET status='needs_recovery',epoch=epoch+1,
                token_hash=NULL,error_code='controller_interrupted',updated_at=? WHERE status='running'""",[time.time()]).rowcount


class UpgradeRecoveryExecution:
    def __init__(self,requests,row,token,permit):
        self.requests,self.row,self.token,self.permit=requests,row,token,permit
        self.original=None;self.approval=None
        self._inspection_binding=None
        self._business_inspection_binding=None

    def _current(self,db):
        r=self.requests;self.permit.check(r.store);r._authority(db,self.row,self.token)
        if self.row['expires_at']<=time.time():raise InstallConflict('原恢复授权已过期。')
        parent,version,root,snapshot=r._state(db,self.row['upgrade_id'],self.row['deployment_id'],self.row['actor_hash'],self.row['session_hash'])
        if (parent['input_hash']!=self.row['upgrade_hash'] or parent['epoch']!=self.row['expected_epoch']
                or parent['expected_head']!=self.row['expected_head'] or root['epoch']!=self.row['maintenance_epoch']
                or not hmac.compare_digest(snapshot,self.row['snapshot_hash'])):
            raise InstallConflict('原资源、私有环境或维护代次在授权后变化，必须另行核对。')
        self.original=version;self.approval=parse_approval(parent['approval_doc'])
        return parent

    def check(self):
        with self.requests.store._write() as db:return self._current(db)

    @property
    def transition(self):
        parent=self.check();old=self.original
        return ReleaseTransition(parent['id'],old.installation_id,old.business_instance_id,
            self.approval.from_release,self.approval.to_release,old.pg_epoch,old.pg_epoch+1,
            self.approval.schema_hash,parent['input_hash'],parent['mode'],parent['reverts'])

    def step(self,name):
        from .application_upgrades import authenticated_upgrade_step
        if name not in STEPS:raise ValueError('未知原升级阶段。')
        with self.requests.store._write() as db:
            parent=self._current(db)
            return authenticated_upgrade_step(self.requests.queue,db,parent,name)

    def bind_native_inspection(self,engine,context,registry):
        from .upgrade_native_inspection import UpgradeNativeInspection
        if type(engine) is not UpgradeNativeInspection or engine.queue is not self.requests.queue:
            raise ValueError('原生核对资源不是此新恢复授权的固定执行器。')
        engine.resources(self,context,registry)
        self._inspection_binding=(engine,context,registry)

    def inspection_resources(self):
        result=()
        for binding in (self._inspection_binding,self._business_inspection_binding):
            if binding is not None:
                engine,context,registry=binding
                result+=engine.resources(self,context,registry)
        return result

    def bind_business_inspection(self,engine,context,registry):
        from .upgrade_business_inspection import UpgradeBusinessInspection
        if type(engine) is not UpgradeBusinessInspection or engine.queue is not self.requests.queue:
            raise ValueError('业务观察不是此恢复授权的固定只读执行器。')
        engine.resources(self,context,registry)
        self._business_inspection_binding=(engine,context,registry)
