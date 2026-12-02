"""Identity-bound upgrade queue and root/native/application publication journal.

Only the OS-leased worker executes a trusted backend. Reads do not run Docker,
SQL migrations or retries. A failed/interrupted mutation retains its original
request, step intents and CIDs and blocks another upgrade until reconciliation.
"""
from dataclasses import asdict,replace
import hashlib
import hmac
import json
import secrets
import sqlite3
import time
import uuid

from .application_versions import ApplicationVersion,ApplicationVersions,_digest
from .backup_requests import BackupRequests,_encoded,_identity
from .coordinator import InstallCoordinator
from .state import InstallConflict
from .upgrade_catalog import ApprovedServiceRuntimes,parse_approval
from .upgrade_contract import ReleaseTransition
from .upgrade_guard import DeploymentGuard


_INPUT=('id','key_hash','deployment_id','target_release','expected_head','actor_hash','session_hash',
    'mode','reverts','approval_doc','created_at','expires_at')


def authenticated_upgrade_step(queue,db,parent,name):
    """Read original evidence without manufacturing a live UpgradeExecution.

    The caller owns authorization/current-state checks. This never claims,
    observes or completes a resource and uses the original immutable input.
    """
    row=db.execute('SELECT * FROM application_upgrade_step WHERE request_id=? AND step=?',[parent['id'],name]).fetchone()
    if row is None:return None
    row=dict(row)
    expected=queue._mac(b'application-upgrade-step-v1\0',{'input_hash':parent['input_hash'],'step':name,'contract_doc':row['contract_doc']})
    if not hmac.compare_digest(row['contract_hash'],expected):raise InstallConflict('原升级资源意图无法认证。')
    if row['container_id'] is not None and not hmac.compare_digest(row['observation_hash'] or '',
            queue._mac(b'application-upgrade-observation-v1\0',{'contract_hash':expected,'container_id':row['container_id']})):
        raise InstallConflict('原升级资源CID无法认证。')
    if row['result_doc'] is not None and not hmac.compare_digest(row['result_hash'] or '',
            queue._mac(b'application-upgrade-step-result-v1\0',{'contract_hash':expected,'result_doc':row['result_doc'],'container_id':row['container_id']})):
        raise InstallConflict('原升级阶段结果无法认证。')
    row['contract']=json.loads(row['contract_doc'])
    row['result']=json.loads(row['result_doc']) if row['result_doc'] is not None else None
    return row


class ApplicationUpgradeRequests:
    def __init__(self,coordinator,catalog,*,authorize,backend=None,no_execution_inspector=None):
        if (not isinstance(coordinator,InstallCoordinator) or not isinstance(catalog,ApprovedServiceRuntimes)
                or not callable(authorize) or (backend is not None and not callable(getattr(backend,'execute',None)))
                or (no_execution_inspector is not None and not callable(no_execution_inspector))):
            raise ValueError('升级队列需要既有控制器、批准目录和明确的部署授权。')
        self.coordinator,self.store,self.catalog=coordinator,coordinator.store,catalog
        self.versions=ApplicationVersions(coordinator)
        self.authorize,self.backend=authorize,backend
        self.authority=None
        self.no_execution_inspector=no_execution_inspector
        with self.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS application_upgrade_request (
                id TEXT PRIMARY KEY,key_hash TEXT NOT NULL UNIQUE,deployment_id TEXT NOT NULL,
                target_release TEXT NOT NULL,expected_head TEXT NOT NULL,actor_hash TEXT NOT NULL,
                session_hash TEXT NOT NULL,mode TEXT NOT NULL,reverts TEXT,approval_doc TEXT NOT NULL,
                created_at REAL NOT NULL,expires_at REAL NOT NULL,input_hash TEXT NOT NULL,
                status TEXT NOT NULL,phase TEXT NOT NULL,epoch INTEGER NOT NULL DEFAULT 0,
                token_hash TEXT,root_epoch INTEGER,error_code TEXT NOT NULL DEFAULT '',
                result_doc TEXT,result_hash TEXT,updated_at REAL NOT NULL)''')
            # A compensated publication retains its failed request on the old
            # immutable head. Serialize active work on the CURRENT head; Root
            # readiness/guard checks still fence all cross-head mutations.
            # Create before dropping the older stricter index, atomically.
            db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS one_active_application_upgrade_per_head
                ON application_upgrade_request(deployment_id,expected_head) WHERE status IN ('queued','running','needs_recovery')''')
            db.execute('DROP INDEX IF EXISTS one_active_application_upgrade')
            db.execute('''CREATE TABLE IF NOT EXISTS application_upgrade_step (
                request_id TEXT NOT NULL,step TEXT NOT NULL,contract_doc TEXT NOT NULL,
                contract_hash TEXT NOT NULL,container_id TEXT,observation_hash TEXT,
                result_doc TEXT,result_hash TEXT,PRIMARY KEY(request_id,step))''')
            if 'guard_doc' not in {row['name'] for row in db.execute('PRAGMA table_info(application_upgrade_request)')}:
                db.execute('ALTER TABLE application_upgrade_request ADD COLUMN guard_doc TEXT')
            columns={row['name'] for row in db.execute('PRAGMA table_info(application_upgrade_request)')}
            for name in ('capacity_doc','capacity_authentication','retry_of','retry_doc'):
                if name not in columns:db.execute('ALTER TABLE application_upgrade_request ADD COLUMN '+name+' TEXT')
            db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS one_preflight_retry_per_parent
                ON application_upgrade_request(retry_of) WHERE retry_of IS NOT NULL''')
        from .upgrade_no_execution import UpgradeNoExecution
        self.no_execution=UpgradeNoExecution(self)
        from .upgrade_reviews import UpgradeReviewRequests
        self.reviews=UpgradeReviewRequests(self)
        self._recoveries=None
        self._compensations=None
        self._compensation_cleanup=None
        self._published_cleanup=None

    @property
    def published_cleanup(self):
        if self._published_cleanup is None:
            from .published_upgrade_cleanup import PublishedUpgradeCleanupRequests
            self._published_cleanup=PublishedUpgradeCleanupRequests(self)
        return self._published_cleanup

    @property
    def compensation_cleanup(self):
        if self._compensation_cleanup is None:
            from .compensation_cleanup import CompensationCleanupRequests
            self._compensation_cleanup=CompensationCleanupRequests(self)
        return self._compensation_cleanup

    @property
    def recoveries(self):
        if self._recoveries is None:
            from .upgrade_recovery import UpgradeRecoveryRequests
            self._recoveries=UpgradeRecoveryRequests(self)
        return self._recoveries

    @property
    def compensations(self):
        if self._compensations is None:
            from .upgrade_compensation_state import CompensationOperations
            self._compensations=CompensationOperations(self)
        return self._compensations

    def _mac(self,domain,value):
        return hmac.digest(self.coordinator.key,domain+_encoded(value),'sha256').hex()

    def _input_hash(self,row):
        values={name:row[name] for name in _INPUT}
        from .upgrade_preflight_retry import parse_retry
        retry=parse_retry(row)
        if retry is not None:
            values.update(guard_doc=row['guard_doc'],retry_doc=row['retry_doc'])
            return self._mac(b'application-upgrade-request-v3\0',values)
        if row.get('guard_doc') is None:
            return self._mac(b'application-upgrade-request-v1\0',values)
        values['guard_doc']=row['guard_doc']
        return self._mac(b'application-upgrade-request-v2\0',values)

    def _authenticated(self,row,*,db=None,_verify_ancestry=True):
        if row is None:raise InstallConflict('原升级请求不存在。')
        row=dict(row)
        if (not hmac.compare_digest(row['input_hash'],self._input_hash(row))
                or row['status'] not in ('queued','running','failed','needs_recovery','succeeded','not_executed','aborted')):
            raise InstallConflict('原升级请求关联无法认证。')
        approval=parse_approval(row['approval_doc'])
        if row.get('guard_doc') is not None:
            guard=DeploymentGuard.parse(row['guard_doc'])
            if guard.head_fingerprint!=row['expected_head']:
                raise InstallConflict('原升级维护绑定与应用指针不符。')
        if approval.document().decode()!=row['approval_doc'] or approval.to_release!=row['target_release'] or approval.mode!=row['mode']:
            raise InstallConflict('原升级批准合同发生变化。')
        self._capacity_document(row)
        if _verify_ancestry and row.get('retry_doc') is not None:
            from .upgrade_preflight_retry import verify_ancestry
            verify_ancestry(self,row,db=db)
        return row

    def _capacity_document(self,row):
        document=row.get('capacity_doc');authentication=row.get('capacity_authentication')
        if document is None and authentication is None:return None
        if (not isinstance(document,str) or len(document.encode())>65536 or not isinstance(authentication,str)
                or not hmac.compare_digest(authentication,self._mac(b'application-upgrade-capacity-v1\0',
                    {'input_hash':row['input_hash'],'capacity_doc':document}))):
            raise InstallConflict('原升级容量合同无法认证。')
        try:
            value=json.loads(document)
            fields={'schema_version','state','operation_epoch','root_epoch','capacity_hash','plan','budget'}
            schema=value.get('schema_version') if isinstance(value,dict) else None
            if (not isinstance(value,dict) or type(schema) is not int or schema not in (1,2)
                    or set(value)!=(fields|{'completion'} if schema==2 else fields)
                    or value['state'] not in ('held','released') or type(value['operation_epoch']) is not int
                    or not 1<=value['operation_epoch']<=row['epoch'] or type(value['root_epoch']) is not int
                    or value['root_epoch']!=row['root_epoch'] or not _digest(value['capacity_hash'])
                    or not isinstance(value['plan'],dict) or not isinstance(value['budget'],dict)
                    or (value['state']=='released' and row['status']!='succeeded')):raise ValueError()
            if schema==2:
                import math
                done=value['completion']
                if (value['state']!='released' or not isinstance(done,dict)
                        or set(done)!={'id','actor_hash','session_hash','source','created_at','published_head','previous_authentication'}
                        or done['source'] not in ('original-worker','authorized-recovery')
                        or type(done['created_at']) not in (int,float) or not math.isfinite(done['created_at'])
                        or done['created_at']<=0 or not all(_digest(done[k]) for k in
                            ('actor_hash','session_hash','published_head','previous_authentication'))):raise ValueError()
                _identity(done['id'])
                original={k:v for k,v in value.items() if k!='completion'};original.update(schema_version=1,state='held')
                expected=self._mac(b'application-upgrade-capacity-v1\0',{'input_hash':row['input_hash'],
                    'capacity_doc':_encoded(original).decode()})
                if not hmac.compare_digest(done['previous_authentication'],expected):raise ValueError()
        except (ValueError,KeyError,TypeError):raise InstallConflict('原升级容量合同字段不匹配。') from None
        return value

    def _save_capacity(self,db,row,value):
        document=_encoded(value).decode()
        if len(document.encode())>65536:raise ValueError('原升级容量合同超出范围。')
        authentication=self._mac(b'application-upgrade-capacity-v1\0',{'input_hash':row['input_hash'],'capacity_doc':document})
        db.execute('UPDATE application_upgrade_request SET capacity_doc=?,capacity_authentication=? WHERE id=?',
            [document,authentication,row['id']])

    def _maintenance_pending(self,row):
        capacity=self._capacity_document(row)
        return row['status']=='succeeded' and capacity is not None and capacity['state']!='released'

    def _require_business_ready(self,db,row):
        # Candidate health is compatible with closed admission. Reopening needs
        # distinct current authority; publication is not business readiness.
        from .published_business_steps import business_ready
        if not business_ready(self,db,row):
            raise InstallConflict('原业务仍需独立授权恢复并核对，不能仅凭版本发布结束维护。')

    def _capacity_completion_ready(self,db,identity,capacity_hash,actor_digest,session_digest):
        """Read-only authority gate, usable before the host ledger is released."""
        BackupRequests._bindings(actor_digest,session_digest)
        row=self._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[_identity(identity)]).fetchone())
        capacity=self._capacity_document(row);head=self._head(db,row['deployment_id'])
        if (row['status']!='succeeded' or capacity is None or capacity['capacity_hash']!=capacity_hash
                or self._public(row)['result']['head_fingerprint']!=head['fingerprint']
                or head['version']['generation_id']!=identity):raise InstallConflict('不能结束其他任务或旧版本的容量维护。')
        version=ApplicationVersion(**head['version'])
        self.authorize(db,version,actor_digest,session_digest,write=True)
        self._require_business_ready(db,row)
        if self.authority is not None:
            self.authority.require_intent(db,version,actor_digest,session_digest,
                action='cleanup',target_release=version.release_digest,original_id=row['id'])
        if capacity['state']!='released':
            root=db.execute('SELECT state,phase,epoch,token_hash FROM maintenance_operation WHERE id=?',
                [version.restore_id or identity]).fetchone()
            if root is None or tuple(root)!=(
                    'awaiting_cutover' if version.restore_id else 'needs_recovery',
                    'upgrade_cleanup_pending',version.root_epoch,None):
                raise InstallConflict('原容量维护状态在收尾前已变化。')
        return row,capacity,head

    def _capacity_complete(self,identity,capacity_hash,*,permit,actor_digest,session_digest,source):
        if source not in ('original-worker','authorized-recovery'):raise ValueError('容量收尾审计来源无效。')
        if permit.coordinator is not self.coordinator:raise ValueError('维护收尾需要同一部署互斥身份。')
        permit.check(self.store)
        with self.store._write() as db:
            row,capacity,head=self._capacity_completion_ready(db,identity,capacity_hash,actor_digest,session_digest)
            ledger=self.coordinator.capacity
            if ledger is None or not ledger.completed(identity,row['deployment_id'],epoch=self._capacity_epoch(db,row)):
                raise InstallConflict('主机账本尚未证明原容量占用已结束。')
            if capacity['state']=='released':return
            version=ApplicationVersion(**head['version'])
            completion={'id':str(uuid.uuid4()),'actor_hash':actor_digest,'session_hash':session_digest,'source':source,
                'created_at':time.time(),'published_head':head['fingerprint'],'previous_authentication':row['capacity_authentication']}
            self._save_capacity(db,row,{**capacity,'schema_version':2,'state':'released','completion':completion})
            db.execute('UPDATE maintenance_operation SET state=?,phase=?,updated_at=? WHERE id=?',[
                'awaiting_cutover' if version.restore_id else 'succeeded','local_ready' if version.restore_id else 'complete',
                time.time(),version.restore_id or identity])

    def _capacity_epoch(self,db,row):
        capacity=self._capacity_document(row)
        if capacity is None:raise InstallConflict('原容量合同不存在。')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='application_upgrade_capacity_handoff'").fetchone():
            from .upgrade_continuation import effective_capacity_epoch
            return effective_capacity_epoch(self,db,row)
        return capacity['operation_epoch']

    def _head(self,db,deployment):
        history,_=self.versions._history(db,deployment)
        if not history:raise InstallConflict('原应用版本尚未登记。')
        return history[-1]

    def _public(self,row):
        row=self._authenticated(row)
        from .upgrade_preflight_retry import public_lineage
        result=None
        if row['result_doc'] is not None:
            if not hmac.compare_digest(row['result_hash'] or '',self._mac(b'application-upgrade-result-v1\0',
                    {'input_hash':row['input_hash'],'result_doc':row['result_doc']})):
                raise InstallConflict('原升级完成凭据无法认证。')
            result=json.loads(row['result_doc'])
        if row['status'] in ('succeeded','not_executed','aborted') and result is None:
            raise InstallConflict('升级缺少已发布或未执行的结束凭据。')
        return {key:row[key] for key in ('id','deployment_id','target_release','mode','reverts','expected_head',
            'status','phase','epoch','root_epoch','error_code','created_at','updated_at')}|{
                'result':result,'maintenance_pending':self._maintenance_pending(row)}|public_lineage(row)

    def get(self,identity,*,actor_digest,session_digest):
        BackupRequests._bindings(actor_digest,session_digest)
        with self.store._write() as db:
            row=self._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[_identity(identity)]).fetchone(),db=db)
            if (row['actor_hash'],row['session_hash'])!=(actor_digest,session_digest):
                raise InstallConflict('原升级请求不属于当前授权身份和会话。')
            head=self._head(db,row['deployment_id'])
            self.authorize(db,ApplicationVersion(**head['version']),actor_digest,session_digest,write=False)
        return self._public(row)

    def catalog_for(self,deployment_id,*,actor_digest,session_digest):
        BackupRequests._bindings(actor_digest,session_digest)
        with self.store._write() as db:
            head=self._head(db,deployment_id);version=ApplicationVersion(**head['version'])
            self.authorize(db,version,actor_digest,session_digest,write=False)
            current=db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[version.generation_id]).fetchone()
            pending=self._maintenance_pending(self._authenticated(current)) if current is not None else False
            from .compensation_cleanup import compensation_cleanup_pending
            pending=pending or compensation_cleanup_pending(self,db,version)
        return {'supported':self.backend is not None and not pending,'maintenance_pending':pending,
            'deployment_id':deployment_id,'expected_head':head['fingerprint'],
            'current_version':self.catalog._pair(version.release_digest)[0].version,
            'current_release':version.release_digest,'current_image':version.image_id,
            'versions':self.catalog.available(version.release_digest,version.image_id)}

    def by_key(self,request_key,*,actor_digest,session_digest):
        BackupRequests._bindings(actor_digest,session_digest)
        key=BackupRequests._key(request_key)
        with self.store._write() as db:
            row=db.execute('SELECT id FROM application_upgrade_request WHERE key_hash=?',[key]).fetchone()
        return self.get(row['id'],actor_digest=actor_digest,session_digest=session_digest) if row else None

    def retry_capability(self,identity,deployment_id,*,actor_digest,session_digest):
        from .upgrade_preflight_retry import retry_capability
        return retry_capability(self,identity,deployment_id,actor_digest=actor_digest,session_digest=session_digest)

    def record(self,identity,deployment_id,*,actor_digest,session_digest):
        """Current authorized read, never permission to replay an old mutation."""
        BackupRequests._bindings(actor_digest,session_digest)
        with self.store._write() as db:
            head=self._head(db,deployment_id)
            self.authorize(db,ApplicationVersion(**head['version']),actor_digest,session_digest,write=False)
            row=self._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[_identity(identity)]).fetchone(),db=db)
            if row['deployment_id']!=deployment_id:raise InstallConflict('原升级不属于当前选择的部署。')
        return self._public(row)|{'origin_current_session':(row['actor_hash'],row['session_hash'])==(actor_digest,session_digest)}

    def records(self,deployment_id,*,cursor,actor_digest,session_digest):
        BackupRequests._bindings(actor_digest,session_digest)
        with self.store._write() as db:
            head=self._head(db,deployment_id)
            self.authorize(db,ApplicationVersion(**head['version']),actor_digest,session_digest,write=False)
            parameters=[deployment_id];condition=''
            if cursor is not None:
                previous=self._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[_identity(cursor)]).fetchone(),db=db)
                if previous['deployment_id']!=deployment_id:raise InstallConflict('历史游标不属于当前部署。')
                condition=' AND (created_at<? OR (created_at=? AND id<?))'
                parameters.extend([previous['created_at'],previous['created_at'],previous['id']])
            rows=db.execute('SELECT * FROM application_upgrade_request WHERE deployment_id=?'+condition+
                ' ORDER BY created_at DESC,id DESC LIMIT 26',parameters).fetchall()
            authenticated=[self._authenticated(row,db=db) for row in rows]
        selected=authenticated[:25]
        return {'deployment_id':deployment_id,'items':[self._public(row) for row in selected],
            'next_cursor':selected[-1]['id'] if len(authenticated)>25 else None}

    def submit(self,request_key,deployment_id,target_release,expected_head,*,actor_digest,session_digest,
               confirmation,mode='upgrade',reverts=None,retry_of=None,expected_retry_epoch=None):
        BackupRequests._bindings(actor_digest,session_digest)
        key=BackupRequests._key(request_key)
        expected_confirmation='UPGRADE APPLICATION ONLY' if mode=='upgrade' else 'ROLLBACK APPLICATION ONLY'
        if retry_of is not None:
            _identity(retry_of)
            if type(expected_retry_epoch) is not int or expected_retry_epoch<1:
                raise ValueError('前检重试需要明确的原失败执行代次。')
            expected_confirmation='RETRY PREFLIGHT APPLICATION ONLY'
        elif expected_retry_epoch is not None:raise ValueError('缺少前检重试的原操作。')
        if (self.backend is None or not _digest(target_release) or not _digest(expected_head)
                or mode not in ('upgrade','rollback') or confirmation!=expected_confirmation
                or (reverts is not None if mode=='upgrade' else reverts is None)):
            raise ValueError('必须选择批准版本、明确当前指针并确认升级或回退。')
        if reverts is not None:_identity(reverts)
        try:
            with self.store._write() as db:
                old=db.execute('SELECT * FROM application_upgrade_request WHERE key_hash=?',[key]).fetchone()
                if old is not None:
                    old=self._authenticated(old,db=db)
                    from .upgrade_preflight_retry import parse_retry
                    previous=parse_retry(old)
                    if (old.get('retry_of'),previous['predecessor_epoch'] if previous else None)!=(retry_of,expected_retry_epoch):
                        raise InstallConflict('原升级请求关联不同的前检尝试。')
                    expected=(deployment_id,target_release,expected_head,actor_digest,session_digest,mode,reverts)
                    if tuple(old[name] for name in ('deployment_id','target_release','expected_head','actor_hash','session_hash','mode','reverts'))!=expected:
                        raise InstallConflict('原升级请求已绑定不同目标、版本或授权。')
                    head=self._head(db,deployment_id)
                    self.authorize(db,ApplicationVersion(**head['version']),actor_digest,session_digest,write=False)
                    return self._public(old)
                head=self._head(db,deployment_id);version=ApplicationVersion(**head['version'])
                self.authorize(db,version,actor_digest,session_digest,write=True)
                if head['fingerprint']!=expected_head:raise InstallConflict('当前应用指针已变化。')
                approval=self.catalog.approve(version.release_digest,version.image_id,target_release,mode=mode)
                if mode=='rollback':
                    _,transitions=self.versions._history(db,deployment_id)
                    source=transitions.get(reverts)
                    if (source is None or source.mode!='upgrade' or source.to_release!=version.release_digest
                            or source.from_release!=target_release or source.to_epoch!=version.pg_epoch
                            or source.schema_hash!=approval.schema_hash):
                        raise InstallConflict('回退不属于当前原升级。')
                guard=self._ready_root(db,version)
                now=time.time()
                row={'id':str(uuid.uuid4()),'key_hash':key,'deployment_id':deployment_id,'target_release':target_release,
                    'expected_head':expected_head,'actor_hash':actor_digest,'session_hash':session_digest,'mode':mode,
                    'reverts':reverts,'approval_doc':approval.document().decode(),'created_at':now,'expires_at':now+300,
                    'guard_doc':guard.document(),'retry_of':retry_of,'retry_doc':None}
                if retry_of is not None:
                    from .upgrade_preflight_retry import bind_retry
                    row['retry_doc']=bind_retry(self,db,retry_of,expected_retry_epoch,version,
                        deployment_id=deployment_id,target_release=target_release,expected_head=expected_head,
                        mode=mode,reverts=reverts,approval_doc=row['approval_doc'])
                if self.authority is not None:
                    self.authority.bind_operation(db,version,actor_digest,session_digest,row['id'],
                        action=mode,target_release=target_release,original_id=reverts)
                db.execute('''INSERT INTO application_upgrade_request
                    (id,key_hash,deployment_id,target_release,expected_head,actor_hash,session_hash,mode,reverts,approval_doc,
                    created_at,expires_at,input_hash,status,phase,updated_at,guard_doc,retry_of,retry_doc)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'queued','queued',?,?,?,?)''',
                    [row[name] for name in _INPUT]+[self._input_hash(row),now,row['guard_doc'],row['retry_of'],row['retry_doc']])
                created=dict(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[row['id']]).fetchone())
            return self._public(created)
        except sqlite3.IntegrityError:
            raise InstallConflict('已有原升级请求，先核对其结果。') from None

    def _ready_root(self,db,version):
        from .compensation_cleanup import compensation_cleanup_pending
        if compensation_cleanup_pending(self,db,version):
            raise InstallConflict('补偿已发布，原预算与维护收尾尚未完成；先核对原收尾任务。')
        current=db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[version.generation_id]).fetchone()
        if current is not None and self._maintenance_pending(self._authenticated(current)):
            raise InstallConflict('应用已更新，原容量维护尚未结束；先查回原任务，不要再次升级。')
        head=self._head(db,version.deployment_id)
        guard=self.no_execution.cursor(db,version,head['fingerprint'])
        if version.restore_id is not None:
            root=db.execute('SELECT kind,state,phase,epoch FROM maintenance_operation WHERE id=?',[version.restore_id]).fetchone()
            if root is None or tuple(root)!=('restore','awaiting_cutover','local_ready',guard.maintenance_epoch):
                raise InstallConflict('原恢复维护边界已变化，不能提交新升级。')
        elif (db.execute("SELECT 1 FROM maintenance_operation WHERE state!='succeeded'").fetchone()
                or db.execute("SELECT 1 FROM operation WHERE status IN ('queued','running','needs_recovery')").fetchone()):
            raise InstallConflict('原安装或维护任务尚未核对完毕。')
        return guard

    def _record(self,identity):
        with self.store._write() as db:
            return self._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[identity]).fetchone(),db=db)

    def run_next(self):
        if self.backend is None:return None
        with self.coordinator.exclusive_operation() as permit:
            with self.store._write() as db:
                row=db.execute("SELECT * FROM application_upgrade_request WHERE status='queued' ORDER BY created_at,id LIMIT 1").fetchone()
                if row is None:return None
                row=self._authenticated(row,db=db);token=secrets.token_urlsafe(32)
                db.execute("UPDATE application_upgrade_request SET status='running',phase='preflight',epoch=epoch+1,token_hash=?,updated_at=? WHERE id=?",[
                    hashlib.sha256(token.encode()).hexdigest(),time.time(),row['id']])
                row=self._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[row['id']]).fetchone(),db=db)
            execution=UpgradeExecution(self,row,token,permit)
            try:
                if row['expires_at']<=time.time():raise UpgradeExpired()
                execution.check()
                self.catalog.revalidate(execution.approval)
                self.backend.execute(execution)
                if not execution.published:raise InstallConflict('新应用版本尚未发布。')
            except Exception as error:
                self._fail(row,token,'request_expired' if isinstance(error,UpgradeExpired) else 'inspection_required')
            return self._public(self._record(row['id']))

    def _fail(self,row,token,code):
        with self.store._write() as db:
            current=self._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[row['id']]).fetchone(),db=db)
            if (current['status']!='running' or current['epoch']!=row['epoch']
                    or not hmac.compare_digest(current['token_hash'] or '',hashlib.sha256(token.encode()).hexdigest())):return
            begun=current['root_epoch'] is not None
            if begun:
                head=self._head(db,row['deployment_id']);version=ApplicationVersion(**head['version'])
                root_id=version.restore_id or row['id']
                db.execute("""UPDATE maintenance_operation SET state='needs_recovery',phase='upgrade_inspect_required',token_hash=NULL,updated_at=?
                    WHERE id=? AND state='running' AND epoch=? AND token_hash=?""",[
                    time.time(),root_id,current['root_epoch'],current['token_hash']])
            db.execute('''UPDATE application_upgrade_request SET status=?,phase=?,epoch=epoch+1,token_hash=NULL,
                error_code=?,updated_at=? WHERE id=?''',[
                'needs_recovery' if begun else 'failed','inspection_required' if begun else 'preflight_failed',code,time.time(),row['id']])

    def interrupt_running(self):
        reviews=self.reviews.interrupt_running()
        recoveries=self.recoveries.interrupt_running()
        # run_agent holds the deployment OS AgentLease before calling this.
        # Fence persisted compensation authority as well, even while no
        # compensation executor/public RPC has been enabled yet.
        self.compensations.expire_queued()
        compensations=self.compensations.interrupt_running()
        cleanups=self.compensation_cleanup.interrupt_running()
        published_cleanups=self.published_cleanup.interrupt_running()
        with self.store._write() as db:
            rows=db.execute("SELECT * FROM application_upgrade_request WHERE status='running'").fetchall()
            for raw in rows:
                row=self._authenticated(raw,db=db)
                if row['root_epoch'] is not None:
                    head=self._head(db,row['deployment_id']);version=ApplicationVersion(**head['version'])
                    db.execute("""UPDATE maintenance_operation SET state='needs_recovery',phase='upgrade_inspect_required',
                        epoch=epoch+1,token_hash=NULL,updated_at=? WHERE id=? AND state='running' AND epoch=? AND token_hash=?""",[
                        time.time(),version.restore_id or row['id'],row['root_epoch'],row['token_hash']])
                db.execute("""UPDATE application_upgrade_request SET status='needs_recovery',phase='inspection_required',
                    epoch=epoch+1,token_hash=NULL,error_code='controller_interrupted',updated_at=? WHERE id=?""",[time.time(),row['id']])
            return len(rows)+reviews+recoveries+compensations+cleanups+published_cleanups


class UpgradeExpired(ValueError):pass


class UpgradeExecution:
    def __init__(self,queue,row,token,permit):
        self.queue,self.row,self.token,self.permit=queue,row,token,permit
        self.approval=parse_approval(row['approval_doc']);self.original=None;self.published=False

    def _current(self,db):
        self.permit.check(self.queue.store)
        current=self.queue._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[self.row['id']]).fetchone(),db=db)
        if (current['status']!='running' or current['epoch']!=self.row['epoch']
                or current['input_hash']!=self.row['input_hash'] or not hmac.compare_digest(
                    current['token_hash'] or '',hashlib.sha256(self.token.encode()).hexdigest())):
            raise InstallConflict('原升级执行代次已失效。')
        head=self.queue._head(db,self.row['deployment_id'])
        if head['fingerprint']!=self.row['expected_head']:raise InstallConflict('旧升级请求不能覆盖当前版本。')
        original=ApplicationVersion(**head['version'])
        self.queue.authorize(db,original,self.row['actor_hash'],self.row['session_hash'],write=True)
        if current['root_epoch'] is None:
            if current.get('guard_doc') is None:
                raise InstallConflict('旧请求缺少维护代次绑定，仅保留历史读取，不能直接执行。')
            expected=DeploymentGuard.parse(current['guard_doc'])
            observed=self.queue._ready_root(db,original)
            if expected!=observed:
                raise InstallConflict('原升级提交时的维护代次已变化。')
        else:
            root=db.execute('SELECT state,phase,epoch,token_hash FROM maintenance_operation WHERE id=?',
                [original.restore_id or self.row['id']]).fetchone()
            if root is None or tuple(root)!=('running','upgrade_application',current['root_epoch'],current['token_hash']):
                raise InstallConflict('原升级维护边界已失效。')
        self.original=original
        return current

    def check(self):
        with self.queue.store._write() as db:return self._current(db)

    @property
    def transition(self):
        self.check()
        return ReleaseTransition(self.row['id'],self.original.installation_id,self.original.business_instance_id,
            self.approval.from_release,self.approval.to_release,self.original.pg_epoch,self.original.pg_epoch+1,
            self.approval.schema_hash,self.row['input_hash'],self.row['mode'],self.row['reverts'])

    def begin(self):
        with self.queue.store._write() as db:
            current=self._current(db)
            if current['root_epoch'] is not None:raise InstallConflict('原升级已开始，不能再次claim。')
            epoch=DeploymentGuard.parse(current['guard_doc']).maintenance_epoch+1
            if self.original.restore_id is not None:
                db.execute("UPDATE maintenance_operation SET state='running',phase='upgrade_application',epoch=?,token_hash=?,updated_at=? WHERE id=?",[
                    epoch,current['token_hash'],time.time(),self.original.restore_id])
            else:
                db.execute("""INSERT INTO maintenance_operation(id,request_key,kind,plan,state,phase,epoch,token_hash,updated_at)
                    VALUES(?,?,'upgrade',?,'running','upgrade_application',?,?,?)""",[
                    self.row['id'],'upgrade-'+self.row['id'],json.dumps({'instance_id':self.original.business_instance_id}),
                    epoch,current['token_hash'],time.time()])
            db.execute("UPDATE application_upgrade_request SET root_epoch=?,phase='claimed',updated_at=? WHERE id=?",[epoch,time.time(),self.row['id']])

    def capacity_reserved(self,*,plan,budget,capacity_hash):
        if not _digest(capacity_hash) or not isinstance(plan,dict) or not isinstance(budget,dict):
            raise ValueError('需要明确的原升级容量计划。')
        with self.queue.store._write() as db:
            row=self._current(db)
            if row['root_epoch'] is None:raise InstallConflict('原升级尚未claim，不能登记容量。')
            value={'schema_version':1,'state':'held','operation_epoch':row['epoch'],'root_epoch':row['root_epoch'],
                'capacity_hash':capacity_hash,'plan':plan,'budget':budget}
            original=self.queue._capacity_document(row)
            if original is not None and original!=value:raise InstallConflict('原容量合同不能覆盖。')
            if original is None:self.queue._save_capacity(db,row,value)

    def _step(self,db,name):
        return authenticated_upgrade_step(self.queue,db,self.row,name)

    def _record_writer(self,db,step):pass

    def _step_complete(self,name,row):
        return row is not None and row['result'] is not None

    def publication_epoch(self,current):return current['root_epoch']

    def business_maintenance_required(self):
        from .release import CHANNEL_SWITCH_MAINTENANCE_CAPABILITY
        return CHANNEL_SWITCH_MAINTENANCE_CAPABILITY in self.queue.catalog.driver(self.approval)[0].capabilities

    def intent(self,step,contract):
        transition=self.transition
        old=self.original
        expected=None
        if (step=='backup' and isinstance(contract,dict)
                and type(contract.get('max_bytes')) is int and 1024**2<=contract['max_bytes']<=1024**4
                and _digest(contract.get('storage_hash')) and _digest(contract.get('capacity_hash'))):
            expected={'name':'siteos-cv-backup-'+uuid.UUID(self.row['id']).hex[:24],
                'image_id':old.image_id,'release_digest':old.release_digest,
                'head_fingerprint':self.row['expected_head'],'max_bytes':contract['max_bytes'],
                'storage_hash':contract['storage_hash'],'capacity_hash':contract['capacity_hash']}
        elif step=='old_application':expected={'container_id':old.container_id,'image_id':old.image_id}
        elif step in ('business_close','business_pause') and self.business_maintenance_required():
            action=step.removeprefix('business_')
            expected={'name':'siteos-cv-job-'+hashlib.sha256((transition.request_id+':business_'+action).encode()).hexdigest()[:24],
                'image_id':self.queue.catalog.driver(self.approval)[1].image_id,
                'transition_hash':hashlib.sha256(transition.document()).hexdigest(),'action':action}
        elif step=='database':
            expected={'name':'siteos-cv-job-'+hashlib.sha256((transition.request_id+':transition_release').encode()).hexdigest()[:24],
                'image_id':self.queue.catalog.driver(self.approval)[1].image_id,
                'transition_hash':hashlib.sha256(transition.document()).hexdigest()}
        elif step=='new_application' and isinstance(contract,dict) and _digest(contract.get('environment_hash')):
            expected={'name':'siteos-cv-app-'+hashlib.sha256(old.deployment_id.encode()).hexdigest()[:24]+
                '-g'+hashlib.sha256(transition.request_id.encode()).hexdigest()[:20],
                'image_id':self.approval.to_image,'release_digest':transition.to_release,
                'generation_id':transition.request_id,'environment_hash':contract['environment_hash']}
        if expected is None or contract!=expected:raise ValueError('升级资源合同未绑定批准版本和原实例。')
        document=_encoded(contract).decode()
        with self.queue.store._write() as db:
            current=self._current(db)
            if current['root_epoch'] is None:raise InstallConflict('原升级尚未claim。')
            capacity=self.queue._capacity_document(current)
            if step=='backup' and capacity is not None and contract['capacity_hash']!=capacity['capacity_hash']:
                raise InstallConflict('原备份没有绑定同一已准入容量。')
            prior={'old_application':'backup','database':'old_application','new_application':'database'}.get(step)
            if self.business_maintenance_required():
                prior={'business_close':'backup','old_application':'business_close',
                    'business_pause':'old_application','database':'business_pause','new_application':'database'}.get(step)
            previous=self._step(db,prior) if prior else None
            if prior and not self._step_complete(prior,previous):raise InstallConflict('前一升级阶段尚无精确结果。')
            existing=self._step(db,step)
            if existing is not None:
                if existing['contract_doc']!=document:raise InstallConflict('原资源意图不能覆盖。')
                return
            digest=self.queue._mac(b'application-upgrade-step-v1\0',{'input_hash':self.row['input_hash'],'step':step,'contract_doc':document})
            db.execute('INSERT INTO application_upgrade_step(request_id,step,contract_doc,contract_hash) VALUES(?,?,?,?)',[
                self.row['id'],step,document,digest])
            self._record_writer(db,step)

    def observe(self,step,identifier):
        if step not in ('backup','business_close','business_pause','database','new_application') or not _digest(identifier):raise ValueError('升级资源CID无效。')
        with self.queue.store._write() as db:
            self._current(db);row=self._step(db,step)
            if row is None:raise ValueError('没有原持久资源意图，不能登记容器。')
            others=db.execute('SELECT step,container_id FROM application_upgrade_step WHERE request_id=? AND step!=?',
                [self.row['id'],step]).fetchall()
            if identifier==self.original.container_id or any(identifier==other['container_id'] for other in others):
                raise ValueError('新资源不能采用旧应用或另一个阶段的CID。')
            if row['container_id'] not in (None,identifier):raise InstallConflict('原升级CID不可替换。')
            digest=self.queue._mac(b'application-upgrade-observation-v1\0',{'contract_hash':row['contract_hash'],'container_id':identifier})
            db.execute('UPDATE application_upgrade_step SET container_id=?,observation_hash=? WHERE request_id=? AND step=?',[
                identifier,digest,self.row['id'],step])
            self._record_writer(db,step)

    def _result(self,step,value):
        document=_encoded(value).decode()
        with self.queue.store._write() as db:
            self._current(db);row=self._step(db,step)
            if row is None or (step!='old_application' and row['container_id'] is None):
                raise ValueError('原升级资源及其CID尚未登记。')
            if row['result_doc'] not in (None,document):raise InstallConflict('原升级阶段结果不能覆盖。')
            digest=self.queue._mac(b'application-upgrade-step-result-v1\0',{
                'contract_hash':row['contract_hash'],'result_doc':document,'container_id':row['container_id']})
            db.execute('UPDATE application_upgrade_step SET result_doc=?,result_hash=? WHERE request_id=? AND step=?',[
                document,digest,self.row['id'],step])
            self._record_writer(db,step)

    def stopped(self,value):
        self.check()
        if value!={'container_id':self.original.container_id,'stopped':True} or type(value.get('stopped')) is not bool:
            raise ValueError('原应用停止结果未绑定精确CID。')
        self._result('old_application',value)

    def business_result(self,action,value):
        """Persist exact closed/drained proof; never an authorization to reopen."""
        from .business_maintenance import parse_business_state
        if action not in ('close','pause') or not self.business_maintenance_required():
            raise ValueError('原升级仅接受签名的关闭或排空凭据。')
        t=self.transition
        value=parse_business_state(t,value,action=action)
        if (value['release_digest'],value['epoch'])!=(t.from_release,t.from_epoch):
            raise ValueError('关闭与排空必须观察原业务版本。')
        if action=='pause':
            with self.queue.store._write() as db:
                self._current(db);closed=self._step(db,'business_close')
            previous=(closed['result'] or closed.get('recovered_result')) if closed is not None else None
            if (not self._step_complete('business_close',closed) or any(
                    value[key]!=previous[key] for key in ('snapshot_hash','accounts'))):
                raise ValueError('排空不能改用另一次捕获的渠道开关。')
        self._result('business_'+action,value)

    def backed_up(self,value):
        """Publish the original current-deployment archive proof, never a path."""
        self.check();old=self.original
        with self.queue.store._write() as db:
            self._current(db);step=self._step(db,'backup')
        from .backup_archive import HEADER_LIMIT
        required={'request_id','deployment_id','instance_id','release_digest','head_fingerprint',
            'native_epoch','service_operation_id','archive_sha256','manifest_sha256','archive_bytes'}
        if (step is None or step['container_id'] is None or not isinstance(value,dict) or set(value)!=required
                or any(value[key]!=expected for key,expected in {
                    'request_id':self.row['id'],'deployment_id':old.deployment_id,'instance_id':old.business_instance_id,
                    'release_digest':old.release_digest,'head_fingerprint':self.row['expected_head'],
                    'native_epoch':old.pg_epoch}.items())
                or type(value['native_epoch']) is not int or type(value['archive_bytes']) is not int
                or not 1<=value['archive_bytes']<=step['contract']['max_bytes']+HEADER_LIMIT+64
                or not _digest(value['archive_sha256']) or not _digest(value['manifest_sha256'])):
            raise ValueError('备份未绑定当前物理部署、版本和原任务，未允许停止应用。')
        _identity(value['service_operation_id'])
        self._result('backup',value)

    def native_result(self,value):
        transition=self.transition
        expected={'request_id':transition.request_id,'installation_id':transition.installation_id,
            'instance_id':transition.instance_id,'release_digest':transition.to_release,'epoch':transition.to_epoch,
            'fingerprint':hashlib.sha256(transition.document()).hexdigest()}
        if (not isinstance(value,dict) or set(value)!=set(expected)|{'replayed'}
                or type(value['epoch']) is not int or type(value['replayed']) is not bool
                or any(value[key]!=item for key,item in expected.items())):
            raise ValueError('原PG转换回执无效。')
        self._result('database',value)

    def publish(self,health):
        transition=self.transition
        with self.queue.store._write() as db:
            current=self._current(db);native=self._step(db,'database');app=self._step(db,'new_application')
            if (native is None or native['result'] is None or app is None or app['container_id'] is None
                    or current['root_epoch'] is None):raise ValueError('升级尚无完整PG结果和新应用CID。')
            version=replace(self.original,sequence=self.original.sequence+1,generation_id=self.row['id'],
                release_digest=transition.to_release,image_id=self.approval.to_image,container_id=app['container_id'],
                pg_epoch=transition.to_epoch,root_epoch=self.publication_epoch(current),environment_hash=app['contract']['environment_hash'],
                previous_hash=self.row['expected_head'],transition_hash=hashlib.sha256(transition.document()).hexdigest())
            receipt=native['result']
        def finish(db,value):
            current=self._current(db)
            latest=self._step(db,'new_application');saved_native=self._step(db,'database')
            if latest!=app or saved_native!=native:raise InstallConflict('原升级资源在发布前已变化。')
            result={'head_fingerprint':self.queue.versions._fingerprint(value),'container_id':value.container_id,
                'release_digest':value.release_digest,'pg_epoch':value.pg_epoch,'root_epoch':value.root_epoch}
            document=_encoded(result).decode()
            db.execute('''UPDATE application_upgrade_request SET status='succeeded',phase='complete',token_hash=NULL,
                result_doc=?,result_hash=?,error_code='',updated_at=? WHERE id=?''',[
                document,self.queue._mac(b'application-upgrade-result-v1\0',{'input_hash':self.row['input_hash'],'result_doc':document}),
                time.time(),self.row['id']])
            capacity=self.queue._capacity_document(current)
            pending=capacity is not None and capacity['state']=='held'
            # Preserve an existing-state admission fence for older controllers
            # that cannot read the new capacity document. They must not admit
            # another mutation while the published original still needs cleanup.
            db.execute('''UPDATE maintenance_operation SET state=?,phase=?,token_hash=NULL,updated_at=? WHERE id=?''',[
                'awaiting_cutover' if value.restore_id is not None else ('needs_recovery' if pending else 'succeeded'),
                'upgrade_cleanup_pending' if pending else ('local_ready' if value.restore_id is not None else 'complete'),
                time.time(),value.restore_id or self.row['id']])
        result=self.queue.versions.append(version,transition,receipt,health,expected_head=self.row['expected_head'],
            permit=self.permit,validate=finish)
        self.published=True
        return result
