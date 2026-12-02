"""Durable compensation identity and fresh authority, not a native executor.

The stable operation owns native/container identities. Short admission and
fixed execution grants own permission; interruption fences the old worker but
never replaces the operation or its observed children. No Web route or public
upgrade capability is enabled by constructing this private state component.
"""
from dataclasses import asdict
import hashlib,hmac,json,math,secrets,sqlite3,time,uuid

from .application_upgrades import ApplicationUpgradeRequests,authenticated_upgrade_step
from .application_versions import ApplicationVersion,_digest
from .backup_requests import BackupRequests,_encoded,_identity
from .coordinator import OperationPermit
from .state import InstallConflict
from .upgrade_catalog import parse_approval
from .upgrade_contract import ReleaseTransition,parse_transition
from .upgrade_recovery import STEPS as ORIGINAL_STEPS

STEPS=('stop_target','database','application')
ADMISSION=300
EXECUTION=1800


class CompensationOperations:
    def __init__(self,queue):
        if not isinstance(queue,ApplicationUpgradeRequests):raise ValueError('补偿记录需要既有原升级队列。')
        self.queue,self.store=queue,queue.store
        # Initialize the existing recovery schema before opening this
        # component's transactions; lazy construction inside BEGIN would
        # contend with the same Root database on a second connection.
        self.recoveries=queue.recoveries
        with self.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS upgrade_compensation_operation(
                id TEXT PRIMARY KEY,key_hash TEXT NOT NULL UNIQUE,original_id TEXT NOT NULL UNIQUE,
                deployment_id TEXT NOT NULL,document TEXT NOT NULL,authentication TEXT NOT NULL,state TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS upgrade_compensation_grant(
                id TEXT PRIMARY KEY,key_hash TEXT NOT NULL UNIQUE,operation_id TEXT NOT NULL,
                original_id TEXT NOT NULL,deployment_id TEXT NOT NULL,document TEXT NOT NULL,
                authentication TEXT NOT NULL,status TEXT NOT NULL,epoch INTEGER NOT NULL DEFAULT 0,
                token_hash TEXT,root_epoch INTEGER)''')
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_compensation_grant ON upgrade_compensation_grant(deployment_id) WHERE status IN ('queued','running')")
            db.execute('''CREATE TABLE IF NOT EXISTS upgrade_compensation_step(
                operation_id TEXT NOT NULL,step TEXT NOT NULL,document TEXT NOT NULL,authentication TEXT NOT NULL,
                container_id TEXT,observation_grant TEXT,observation_auth TEXT,result_doc TEXT,result_grant TEXT,result_auth TEXT,
                PRIMARY KEY(operation_id,step))''')

    def _mac(self,purpose,value):return self.queue._mac(b'upgrade-compensation-'+purpose+b'-v1\0',value)

    def _signed(self,raw,purpose):
        if raw is None:raise InstallConflict('原补偿记录不存在。')
        row=dict(raw);doc=row['document']
        if (not isinstance(doc,str) or len(doc.encode())>65536
                or not hmac.compare_digest(row['authentication'],self._mac(purpose,{'document':doc}))):
            raise InstallConflict('原补偿记录无法认证。')
        try:
            value=json.loads(doc)
            if not isinstance(value,dict) or _encoded(value).decode()!=doc:raise ValueError()
        except (ValueError,TypeError):raise InstallConflict('原补偿记录字段无效。') from None
        row['input']=value;return row

    def _plan(self,db,identity):
        row=self._signed(db.execute('SELECT * FROM upgrade_compensation_operation WHERE id=?',[_identity(identity)]).fetchone(),b'operation')
        value=row['input'];fields={'schema_version','id','key_hash','original_id','deployment_id','expected_head',
            'original_epoch','original_hash','original_version','original_transition','reverse_approval','snapshot_hash',
            'actor_hash','session_hash','created_at'}
        if (set(value)!=fields or type(value['schema_version']) is not int or value['schema_version']!=1
                or any(value[k]!=row[k] for k in ('id','key_hash','original_id','deployment_id'))
                or row['state'] not in ('proposed','running','needs_recovery','published')
                or type(value['original_epoch']) is not int or value['original_epoch']<1
                or any(not _digest(value[k]) for k in ('key_hash','expected_head','original_hash','snapshot_hash','actor_hash','session_hash'))):
            raise InstallConflict('原补偿逻辑身份或状态无效。')
        original=parse_transition(_encoded(value['original_transition']));version=ApplicationVersion(**value['original_version'])
        approval=parse_approval(_encoded(value['reverse_approval']))
        if (original.request_id!=row['original_id'] or original.contract_hash!=value['original_hash']
                or (original.installation_id,original.instance_id,original.from_release,original.from_epoch)
                    !=(version.installation_id,version.business_instance_id,version.release_digest,version.pg_epoch)
                or approval.from_release!=original.to_release or approval.to_release!=version.release_digest
                or approval.to_image!=version.image_id or approval.schema_hash!=original.schema_hash
                or approval.mode!=('rollback' if original.mode=='upgrade' else 'upgrade')):
            raise InstallConflict('原补偿的反向转换与原未发布版本不同。')
        return row

    def _grant(self,db,identity):
        row=self._signed(db.execute('SELECT * FROM upgrade_compensation_grant WHERE id=?',[_identity(identity)]).fetchone(),b'grant')
        value=row['input'];fields={'id','key_hash','operation_id','original_id','deployment_id','operation_auth',
            'actor_hash','session_hash','maintenance_epoch','created_at','expires_at'}
        if (set(value)!=fields or any(value[k]!=row[k] for k in ('id','key_hash','operation_id','original_id','deployment_id'))
                or row['status'] not in ('queued','running','needs_recovery','expired','rejected','succeeded')
                or type(value['maintenance_epoch']) is not int or value['maintenance_epoch']<1
                or any(not _digest(value[k]) for k in ('key_hash','operation_auth','actor_hash','session_hash'))
                or any(type(value[k]) not in (int,float) or not math.isfinite(value[k]) for k in ('created_at','expires_at'))
                or value['expires_at']!=value['created_at']+EXECUTION
                or type(row['epoch']) is not int or row['epoch']<0
                or (row['status'] in ('queued','expired','rejected') and (row['epoch']!=0 or row['root_epoch'] is not None or row['token_hash'] is not None))
                or (row['status'] in ('running','needs_recovery','succeeded') and row['root_epoch']!=value['maintenance_epoch']+1)
                or (row['status']=='succeeded' and row['epoch']!=1)
                or (row['status']=='running' and not _digest(row['token_hash']))
                or (row['status']!='running' and row['token_hash'] is not None)):
            raise InstallConflict('原补偿新授权无法认证。')
        return row

    def _material(self,db,parent,*,include_empty_retry=False):
        names=[r[0] for r in db.execute('SELECT step FROM application_upgrade_step WHERE request_id=?',[parent['id']])]
        if any(name not in ORIGINAL_STEPS for name in names):
            raise InstallConflict('原升级存在未知步骤。')
        steps={name:authenticated_upgrade_step(self.queue,db,parent,name) for name in names}
        native=steps.get('database');backup=steps.get('backup')
        if native is None or native['container_id'] is None or backup is None or backup['result'] is None:
            raise InstallConflict('补偿提案需要已登记原native任务及原备份；提交与否仍须实际核验。')
        raw=db.execute('SELECT sealed FROM deployment_secret WHERE label=?',['application-upgrade-env:'+parent['id']]).fetchone()
        if raw is None:raise InstallConflict('原升级私有环境缺失。')
        # Schema-only NULL columns must not invalidate pre-retry receipts.
        # Nonempty lineage remains part of the authenticated material.
        parent=dict(parent)
        if (not include_empty_retry and {'retry_of','retry_doc'}<=parent.keys()
                and parent['retry_of'] is None and parent['retry_doc'] is None):
            parent.pop('retry_of');parent.pop('retry_doc')
        return self._mac(b'original-material',{'parent':parent,'steps':steps,
            'sealed_hash':hashlib.sha256(bytes(raw[0])).hexdigest()})

    def _material_matches(self,db,parent,expected):
        if not _digest(expected):return False
        if hmac.compare_digest(self._material(db,parent),expected):return True
        # A reviewed intermediate release also issued receipts containing both
        # explicit NULLs. Accept that exact shape without rewriting history.
        return ({'retry_of','retry_doc'}<=parent.keys()
            and parent['retry_of'] is None and parent['retry_doc'] is None
            and hmac.compare_digest(self._material(db,parent,include_empty_retry=True),expected))

    def _state(self,db,plan,actor,session):
        value=plan['input'];q=self.queue
        parent,head,version=self.recoveries._parent(db,plan['original_id'],plan['deployment_id'],actor,session,write=True)
        if (parent['status']!='needs_recovery' or parent['token_hash'] is not None or parent['phase']!='inspection_required'
                or parent['epoch']!=value['original_epoch'] or parent['input_hash']!=value['original_hash']
                or head['fingerprint']!=value['expected_head'] or head['version']!=value['original_version']
                or not self._material_matches(db,parent,value['snapshot_hash'])):raise InstallConflict('原升级材料或应用指针已变化。')
        root_id=version.restore_id or parent['id']
        root=db.execute('SELECT * FROM maintenance_operation WHERE id=?',[root_id]).fetchone()
        if (root is None or root['kind']!=('restore' if version.restore_id else 'upgrade')
                or root['state']!='needs_recovery' or root['phase'] not in ('upgrade_inspect_required','upgrade_compensate_inspect_required')
                or root['token_hash'] is not None or root['epoch']<parent['root_epoch']):
            raise InstallConflict('原维护状态不能授予补偿。')
        self._steps(db,plan)
        return parent,version,dict(root),root_id

    @staticmethod
    def _public(plan):return {k:plan[k] for k in ('id','original_id','deployment_id','state')}

    def get(self,identity,*,actor_digest,session_digest):
        with self.store._write() as db:
            plan=self._plan(db,identity)
            self.recoveries._parent(db,plan['original_id'],plan['deployment_id'],actor_digest,session_digest)
            if plan['state']=='published':
                from .upgrade_compensation_publication import CompensationPublicationRecords
                CompensationPublicationRecords(self,readonly=True).record(db,identity)
            return self._public(plan)

    def transition(self,identity,*,actor_digest,session_digest):
        with self.store._write() as db:
            plan=self._plan(db,identity)
            self.recoveries._parent(db,plan['original_id'],plan['deployment_id'],actor_digest,session_digest)
            return self._transition(plan)

    def by_key(self,key,original_id,deployment,*,actor_digest,session_digest):
        key=BackupRequests._key(key)
        with self.store._write() as db:
            self.recoveries._parent(db,original_id,deployment,actor_digest,session_digest)
            found=db.execute('SELECT id FROM upgrade_compensation_operation WHERE key_hash=?',[key]).fetchone()
            if found is None:return None
            plan=self._plan(db,found['id']);value=plan['input']
            if (plan['original_id'],plan['deployment_id'],value['actor_hash'],value['session_hash'])!=(
                    original_id,deployment,actor_digest,session_digest):
                raise InstallConflict('原补偿key不属于此原请求和会话。')
            if plan['state']=='published':
                from .upgrade_compensation_publication import CompensationPublicationRecords
                CompensationPublicationRecords(self,readonly=True).record(db,plan['id'])
            return self._public(plan)

    def grant_by_key(self,key,identity,*,actor_digest,session_digest):
        key=BackupRequests._key(key)
        with self.store._write() as db:
            plan=self._plan(db,identity)
            self.recoveries._parent(db,plan['original_id'],plan['deployment_id'],actor_digest,session_digest)
            found=db.execute('SELECT id FROM upgrade_compensation_grant WHERE key_hash=?',[key]).fetchone()
            if found is None:return None
            row=self._grant(db,found['id']);value=row['input']
            if (row['operation_id'],value['operation_auth'],value['actor_hash'],value['session_hash'])!=(
                    identity,plan['authentication'],actor_digest,session_digest):
                raise InstallConflict('原补偿授权key不属于此操作和会话。')
            if row['status']=='succeeded':
                from .upgrade_compensation_publication import CompensationPublicationRecords
                pub=CompensationPublicationRecords(self,readonly=True).record(db,identity)
                if pub['grant_id']!=row['id']:raise InstallConflict('原授权没有对应发布凭据。')
            return self._grant_public(row)

    @staticmethod
    def _grant_public(row):return {k:row[k] for k in ('id','operation_id','status','epoch','root_epoch')}

    def grant(self,identity,*,actor_digest,session_digest):
        with self.store._write() as db:
            row=self._grant(db,identity);plan=self._plan(db,row['operation_id'])
            if row['input']['operation_auth']!=plan['authentication']:raise InstallConflict('授权不属于此原补偿合同。')
            self.recoveries._parent(db,plan['original_id'],plan['deployment_id'],actor_digest,session_digest)
            if row['status']=='succeeded':
                from .upgrade_compensation_publication import CompensationPublicationRecords
                published=CompensationPublicationRecords(self,readonly=True).record(db,plan['id'])
                if published['grant_id']!=identity:raise InstallConflict('原授权没有对应的发布完成凭据。')
            return self._grant_public(row)

    @staticmethod
    def _transition(plan):
        value=plan['input'];original=parse_transition(_encoded(value['original_transition']))
        approval=parse_approval(_encoded(value['reverse_approval']))
        return ReleaseTransition(plan['id'],original.installation_id,original.instance_id,
            original.to_release,original.from_release,original.to_epoch,original.to_epoch+1,
            original.schema_hash,plan['authentication'],approval.mode,
            original.request_id if approval.mode=='rollback' else None)

    def propose(self,key,original_id,deployment,expected_epoch,*,actor_digest,session_digest,confirmation):
        if confirmation!='COMPENSATE ORIGINAL UPGRADE' or type(expected_epoch) is not int or expected_epoch<1:
            raise ValueError('必须明确确认原升级补偿及其执行代次。')
        BackupRequests._bindings(actor_digest,session_digest);key=BackupRequests._key(key);_identity(original_id)
        with self.store._write() as db:
            existing=db.execute('SELECT id FROM upgrade_compensation_operation WHERE key_hash=?',[key]).fetchone()
            if existing is not None:
                plan=self._plan(db,existing[0]);value=plan['input']
                self.recoveries._parent(db,original_id,deployment,actor_digest,session_digest)
                if (plan['original_id'],plan['deployment_id'],value['original_epoch'],value['actor_hash'],value['session_hash'])!=(
                        original_id,deployment,expected_epoch,actor_digest,session_digest):raise InstallConflict('原补偿key不能更换身份或输入。')
                return self._public(plan)
            parent,version,root,_=self.recoveries._state(db,original_id,deployment,actor_digest,session_digest)
            if parent['epoch']!=expected_epoch:raise InstallConflict('原任务执行代次已变化。')
            if db.execute('SELECT 1 FROM upgrade_compensation_operation WHERE original_id=?',[original_id]).fetchone():
                raise InstallConflict('已有原补偿操作；请为原操作重新授权，不另建native身份。')
            original_approval=parse_approval(parent['approval_doc'])
            original=ReleaseTransition(original_id,version.installation_id,version.business_instance_id,
                original_approval.from_release,original_approval.to_release,version.pg_epoch,version.pg_epoch+1,
                original_approval.schema_hash,parent['input_hash'],parent['mode'],parent['reverts'])
            reverse=self.queue.catalog.approve(original_approval.to_release,original_approval.to_image,
                version.release_digest,mode='rollback' if parent['mode']=='upgrade' else 'upgrade')
            identity=str(uuid.uuid4())
            if self.queue.authority is not None:
                self.queue.authority.bind_operation(db,version,actor_digest,session_digest,identity,
                    action='compensate',target_release=parent['target_release'],original_id=original_id)
            value={'schema_version':1,'id':identity,'key_hash':key,'original_id':original_id,'deployment_id':deployment,
                'expected_head':parent['expected_head'],'original_epoch':expected_epoch,'original_hash':parent['input_hash'],
                'original_version':asdict(version),'original_transition':asdict(original),'reverse_approval':asdict(reverse),
                'snapshot_hash':self._material(db,parent),'actor_hash':actor_digest,'session_hash':session_digest,'created_at':time.time()}
            doc=_encoded(value).decode();auth=self._mac(b'operation',{'document':doc})
            db.execute("INSERT INTO upgrade_compensation_operation VALUES(?,?,?,?,?,?,'proposed')",[
                identity,key,original_id,deployment,doc,auth])
            return self._public(self._plan(db,identity))

    def maintenance_epoch(self,identity,*,actor_digest,session_digest):
        with self.store._write() as db:
            plan=self._plan(db,identity)
            return self._state(db,plan,actor_digest,session_digest)[2]['epoch']

    def authorize(self,key,identity,expected_epoch,*,actor_digest,session_digest,confirmation):
        if confirmation!='AUTHORIZE ORIGINAL COMPENSATION' or type(expected_epoch) is not int or expected_epoch<1:
            raise ValueError('需要新授权明确继续原补偿。')
        BackupRequests._bindings(actor_digest,session_digest);key=BackupRequests._key(key)
        self.expire_queued()
        with self.store._write() as db:
            plan=self._plan(db,identity)
            old=db.execute('SELECT id FROM upgrade_compensation_grant WHERE key_hash=?',[key]).fetchone()
            if old is not None:
                row=self._grant(db,old[0]);value=row['input']
                self.recoveries._parent(db,plan['original_id'],plan['deployment_id'],actor_digest,session_digest)
                if value['operation_auth']!=plan['authentication'] or (row['operation_id'],value['actor_hash'],value['session_hash'],value['maintenance_epoch'])!=(identity,actor_digest,session_digest,expected_epoch):
                    raise InstallConflict('授权key已绑定其他补偿、人员或代次。')
                return self._grant_public(row)
            parent,version,root,_=self._state(db,plan,actor_digest,session_digest)
            if self.queue.authority is not None:
                self.queue.authority.bind_operation(db,version,actor_digest,session_digest,identity,
                    action='compensate',target_release=parent['target_release'],original_id=plan['original_id'])
            if root['epoch']!=expected_epoch:raise InstallConflict('原补偿维护代次已变化。')
            if db.execute("SELECT 1 FROM application_upgrade_recovery WHERE upgrade_id=? AND status IN ('queued','running')",[plan['original_id']]).fetchone():
                raise InstallConflict('另一个原升级恢复仍在排队或执行。')
            if db.execute('SELECT count(*) FROM upgrade_compensation_grant WHERE operation_id=?',[identity]).fetchone()[0]>=64:
                raise InstallConflict('原补偿授权历史已达有界上限。')
            grant_id=str(uuid.uuid4());now=time.time()
            value={'id':grant_id,'key_hash':key,'operation_id':identity,'original_id':plan['original_id'],
                'deployment_id':plan['deployment_id'],'operation_auth':plan['authentication'],
                'actor_hash':actor_digest,'session_hash':session_digest,'maintenance_epoch':expected_epoch,
                'created_at':now,'expires_at':now+EXECUTION}
            doc=_encoded(value).decode()
            try:db.execute("INSERT INTO upgrade_compensation_grant(id,key_hash,operation_id,original_id,deployment_id,document,authentication,status) VALUES(?,?,?,?,?,?,?,'queued')",
                [grant_id,key,identity,plan['original_id'],plan['deployment_id'],doc,self._mac(b'grant',{'document':doc})])
            except sqlite3.IntegrityError:raise InstallConflict('原部署已有待执行补偿授权；先核对原请求。') from None
            return self._grant_public(self._grant(db,grant_id))

    def expire_queued(self):
        count=0
        with self.store._write() as db:
            for raw in db.execute("SELECT id FROM upgrade_compensation_grant WHERE status='queued'").fetchall():
                row=self._grant(db,raw[0]);value=row['input']
                if time.time()>=min(value['expires_at'],value['created_at']+ADMISSION):
                    db.execute("UPDATE upgrade_compensation_grant SET status='expired' WHERE id=?",[row['id']]);count+=1
        return count

    def claim(self,identity,*,permit):
        if not isinstance(permit,OperationPermit) or permit.coordinator is not self.queue.coordinator:
            raise ValueError('补偿领取需要同Root互斥身份。')
        permit.check(self.store)
        self.expire_queued()
        with self.store._write() as db:
            grant=self._grant(db,identity);plan=self._plan(db,grant['operation_id']);value=grant['input']
            _,_,root,root_id=self._state(db,plan,value['actor_hash'],value['session_hash'])
            if (grant['status']!='queued' or root['epoch']!=value['maintenance_epoch']
                    or value['operation_auth']!=plan['authentication']
                    or time.time()>=min(value['expires_at'],value['created_at']+ADMISSION)):
                raise InstallConflict('原补偿授权已经领取、过期或失去当前维护身份。')
            token=secrets.token_urlsafe(32);token_hash=hashlib.sha256(token.encode()).hexdigest();epoch=root['epoch']+1
            db.execute("UPDATE upgrade_compensation_grant SET status='running',epoch=epoch+1,token_hash=?,root_epoch=? WHERE id=?",[token_hash,epoch,identity])
            db.execute("UPDATE maintenance_operation SET state='running',phase='upgrade_compensate',epoch=?,token_hash=?,updated_at=? WHERE id=?",[epoch,token_hash,time.time(),root_id])
            db.execute("UPDATE upgrade_compensation_operation SET state='running' WHERE id=?",[plan['id']])
            grant=self._grant(db,identity)
        return CompensationExecution(self,grant,token,permit)

    def _steps(self,db,plan):
        rows=db.execute('SELECT * FROM upgrade_compensation_step WHERE operation_id=?',[plan['id']]).fetchall()
        if len(rows)>len(STEPS):raise InstallConflict('原补偿存在额外未知步骤。')
        result={}
        for raw in rows:
            row=self._signed(raw,b'step');value=row['input'];name=row['step']
            if (name not in STEPS or set(value)!={'operation_auth','step','contract','grant_id'}
                    or value['operation_auth']!=plan['authentication'] or value['step']!=name
                    or not isinstance(value['contract'],dict)):raise InstallConflict('原补偿步骤合同不同。')
            creator=self._grant(db,value['grant_id'])
            if creator['operation_id']!=plan['id'] or creator['input']['operation_auth']!=plan['authentication']:
                raise InstallConflict('原补偿步骤授权不属于此操作合同。')
            cid=row['container_id']
            if cid is not None:
                observer=self._grant(db,row['observation_grant'])
                expected=self._mac(b'cid',{'input':row['authentication'],'container_id':cid,'grant':observer['authentication']})
                if name=='application':
                    from .compensation_application_discovery import application_observation_auth
                    expected=application_observation_auth(self,db,plan,row,expected)
                elif name=='database':
                    from .compensation_native_discovery import native_observation_auth
                    expected=native_observation_auth(self,db,plan,row,expected)
                if (not _digest(cid) or observer['operation_id']!=plan['id'] or observer['input']['operation_auth']!=plan['authentication'] or not hmac.compare_digest(row['observation_auth'] or '',
                        expected)):
                    raise InstallConflict('原补偿CID观察无法认证。')
            elif row['observation_grant'] is not None or row['observation_auth'] is not None:
                raise InstallConflict('原补偿CID观察不完整。')
            elif name=='application':
                from .compensation_application_discovery import application_observation_auth
                application_observation_auth(self,db,plan,row,None)
            elif name=='database':
                from .compensation_native_discovery import native_observation_auth
                native_observation_auth(self,db,plan,row,None)
            result_value=None
            if row['result_doc'] is not None:
                writer=self._grant(db,row['result_grant'])
                if (cid is None or writer['operation_id']!=plan['id'] or writer['input']['operation_auth']!=plan['authentication'] or not hmac.compare_digest(row['result_auth'] or '',
                        self._mac(b'result',{'input':row['authentication'],'container_id':cid,'document':row['result_doc'],'grant':writer['authentication']}))):
                    raise InstallConflict('原补偿步骤结果无法认证。')
                result_value=json.loads(row['result_doc'])
            elif row['result_grant'] is not None or row['result_auth'] is not None:raise InstallConflict('原补偿结果不完整。')
            result[name]={**row,'contract':value['contract'],'result':result_value}
        return result

    def interrupt_running(self):
        """Worker startup only, after acquiring the deployment OS AgentLease."""
        count=0
        with self.store._write() as db:
            for raw in db.execute("SELECT id FROM upgrade_compensation_grant WHERE status='running'").fetchall():
                grant=self._grant(db,raw[0]);plan=self._plan(db,grant['operation_id'])
                old=ApplicationVersion(**plan['input']['original_version']);root_id=old.restore_id or plan['original_id']
                db.execute("UPDATE maintenance_operation SET state='needs_recovery',phase='upgrade_compensate_inspect_required',token_hash=NULL,updated_at=? WHERE id=? AND state='running' AND phase='upgrade_compensate' AND epoch=? AND token_hash=?",[time.time(),root_id,grant['root_epoch'],grant['token_hash']])
                db.execute("UPDATE upgrade_compensation_grant SET status='needs_recovery',epoch=epoch+1,token_hash=NULL WHERE id=?",[grant['id']])
                db.execute("UPDATE upgrade_compensation_operation SET state='needs_recovery' WHERE id=?",[plan['id']]);count+=1
        return count


class CompensationExecution:
    def __init__(self,operations,row,token,permit):self.operations,self.row,self.token,self.permit=operations,row,token,permit

    def _current(self,db):
        o=self.operations;q=o.queue;self.permit.check(o.store)
        grant=o._grant(db,self.row['id']);plan=o._plan(db,grant['operation_id']);value=grant['input']
        parent,head,version=o.recoveries._parent(db,plan['original_id'],plan['deployment_id'],value['actor_hash'],value['session_hash'],write=True)
        root_id=version.restore_id or parent['id']
        root=db.execute('SELECT state,phase,epoch,token_hash FROM maintenance_operation WHERE id=?',[root_id]).fetchone()
        if (grant['status']!='running' or grant['epoch']!=self.row['epoch'] or grant['authentication']!=self.row['authentication']
                or grant['token_hash']!=hashlib.sha256(self.token.encode()).hexdigest() or plan['state']!='running'
                or value['operation_auth']!=plan['authentication'] or time.time()>=value['expires_at']
                or head['fingerprint']!=plan['input']['expected_head'] or head['version']!=plan['input']['original_version']
                or not o._material_matches(db,parent,plan['input']['snapshot_hash']) or root is None
                or tuple(root)!=('running','upgrade_compensate',grant['root_epoch'],grant['token_hash'])):
            raise InstallConflict('原补偿执行授权已失效或原材料变化。')
        o._steps(db,plan)
        return plan,grant

    def check(self):
        with self.operations.store._write() as db:return self._current(db)[0]

    def interrupt(self):
        """Relinquish only this worker's exact grant after an uncertain failure.

        No business authorization is required to revoke one's own capability;
        otherwise an expired/revoked user could leave maintenance held forever.
        The OS-owned permit, original token and monotonic epochs still apply.
        This never undoes native work, releases capacity or affects a successor.
        """
        o=self.operations;self.permit.check(o.store)
        with o.store._write() as db:
            grant=o._grant(db,self.row['id']);plan=o._plan(db,grant['operation_id'])
            if (grant['authentication']!=self.row['authentication']
                    or grant['root_epoch']!=self.row['root_epoch']
                    or grant['input']['operation_auth']!=plan['authentication']):
                raise InstallConflict('补偿执行器不能中断其他授权。')
            if grant['status']=='needs_recovery' and grant['epoch']==self.row['epoch']+1:
                return o._grant_public(grant)
            if (grant['status']!='running' or grant['epoch']!=self.row['epoch']
                    or grant['token_hash']!=hashlib.sha256(self.token.encode()).hexdigest()
                    or plan['state']!='running'):
                raise InstallConflict('原补偿执行器已经失去中断自身任务的能力。')
            version=ApplicationVersion(**plan['input']['original_version'])
            root_id=version.restore_id or plan['original_id']
            cursor=db.execute("UPDATE maintenance_operation SET state='needs_recovery',phase='upgrade_compensate_inspect_required',token_hash=NULL,updated_at=? WHERE id=? AND state='running' AND phase='upgrade_compensate' AND epoch=? AND token_hash=?",
                [time.time(),root_id,grant['root_epoch'],grant['token_hash']])
            if cursor.rowcount!=1:raise InstallConflict('当前Root已属于其他执行者，未中断或覆盖。')
            db.execute("UPDATE upgrade_compensation_grant SET status='needs_recovery',epoch=epoch+1,token_hash=NULL WHERE id=?",[grant['id']])
            db.execute("UPDATE upgrade_compensation_operation SET state='needs_recovery' WHERE id=?",[plan['id']])
            return o._grant_public(o._grant(db,grant['id']))

    @property
    def transition(self):return self.operations._transition(self.check())

    def step(self,name):
        if name not in STEPS:raise ValueError('未知补偿步骤。')
        with self.operations.store._write() as db:
            plan,_=self._current(db);return self.operations._steps(db,plan).get(name)

    def intent(self,name,contract):
        if name not in STEPS or not isinstance(contract,dict):raise ValueError('补偿步骤必须使用封闭合同。')
        o=self.operations
        with o.store._write() as db:
            plan,grant=self._current(db);old=o._steps(db,plan).get(name)
            parent=o.queue._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',
                [plan['original_id']]).fetchone())
            if authenticated_upgrade_step(o.queue,db,parent,'business_close') is not None:
                from .compensation_business_steps import require_write_contract
                require_write_contract(self,db,parent,name,contract)
            if old is not None:
                if old['contract']!=contract:raise InstallConflict('原补偿步骤不能替换合同。')
                return old
            value={'operation_auth':plan['authentication'],'step':name,'contract':contract,'grant_id':grant['id']}
            doc=_encoded(value).decode()
            if len(doc.encode())>65536:raise ValueError('补偿合同超过有界范围。')
            db.execute('INSERT INTO upgrade_compensation_step(operation_id,step,document,authentication) VALUES(?,?,?,?)',
                [plan['id'],name,doc,o._mac(b'step',{'document':doc})])

    def observe(self,name,container_id):
        if name not in STEPS or not _digest(container_id):raise ValueError('补偿观察必须是明确原CID。')
        o=self.operations
        with o.store._write() as db:
            plan,grant=self._current(db);old=o._steps(db,plan).get(name)
            if old is None:raise InstallConflict('补偿步骤意图不存在。')
            if old['container_id'] is not None:
                if old['container_id']!=container_id:raise InstallConflict('原补偿步骤已有不同CID，必须核对原结果。')
                return
            auth=o._mac(b'cid',{'input':old['authentication'],'container_id':container_id,'grant':grant['authentication']})
            db.execute('UPDATE upgrade_compensation_step SET container_id=?,observation_grant=?,observation_auth=? WHERE operation_id=? AND step=?',
                [container_id,grant['id'],auth,plan['id'],name])

    def result(self,name,value):
        if name not in STEPS or not isinstance(value,dict):raise ValueError('补偿结果需要封闭结构。')
        o=self.operations;doc=_encoded(value).decode()
        if len(doc.encode())>65536:raise ValueError('补偿结果超过有界范围。')
        with o.store._write() as db:
            plan,grant=self._current(db);old=o._steps(db,plan).get(name)
            if old is None or old['container_id'] is None:raise InstallConflict('补偿原CID尚未登记。')
            if old['result_doc'] is not None:
                if old['result_doc']!=doc:raise InstallConflict('原补偿结果不能替换。')
                return
            auth=o._mac(b'result',{'input':old['authentication'],'container_id':old['container_id'],'document':doc,'grant':grant['authentication']})
            db.execute('UPDATE upgrade_compensation_step SET result_doc=?,result_grant=?,result_auth=? WHERE operation_id=? AND step=?',
                [doc,grant['id'],auth,plan['id'],name])
