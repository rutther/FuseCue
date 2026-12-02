"""Fresh, fenced authority to restore a published compensation and finish it.

Publication/original work remains immutable. Business switch restoration uses
its own scope and child journal; code/native transitions are never replayed.
Root and capacity are separate journals;
completed ledger work is read back under a fresh grant after an interrupted
Root audit. Metadata readers never acquire a ledger writer inside Root.
"""
import hashlib,hmac,json,math,secrets,sqlite3,time,uuid
from pathlib import Path

from .application_versions import ApplicationVersion,_digest
from .backup_requests import BackupRequests,_encoded,_identity
from .capacity import CapacityError
from .coordinator import OperationPermit
from .state import InstallConflict
from .storage import StorageRegistry

ADMISSION=300
EXECUTION=3600


def _hash(value):return hashlib.sha256(_encoded(value)).hexdigest()
def _clock(value):return type(value) in (int,float) and math.isfinite(value) and value>0


class CleanupRecords:
    """Bounded authentication only; no schema initialization or live grant."""
    def __init__(self,queue):self.queue,self.store=queue,queue.store

    def mac(self,purpose,document):
        return self.queue._mac(b'compensation-cleanup-'+purpose+b'-v1\0',{'document':document})

    def _read(self,row,purpose):
        if row is None:raise InstallConflict('补偿收尾凭据缺失。')
        row=dict(row);doc=row['document']
        if (not isinstance(doc,str) or len(doc.encode())>65536
                or not isinstance(row['authentication'],str)
                or not hmac.compare_digest(row['authentication'],self.mac(purpose,doc))):
            raise InstallConflict('补偿收尾凭据无法认证。')
        try:
            value=json.loads(doc)
            if not isinstance(value,dict) or _encoded(value).decode()!=doc:raise ValueError()
        except (ValueError,TypeError):raise InstallConflict('补偿收尾文档无效。') from None
        return row,value

    def publication(self,db,operation):
        from .retained_compensations import CompensationEvidenceRecords
        from .upgrade_compensation_publication import CompensationPublicationRecords
        return CompensationPublicationRecords(CompensationEvidenceRecords(self.queue),readonly=True).record(db,_identity(operation))

    def request(self,db,identity):
        row,v=self._read(db.execute('SELECT * FROM upgrade_compensation_cleanup_request WHERE id=?',[_identity(identity)]).fetchone(),b'request')
        fields={'id','key_hash','operation_id','deployment_id','publication_hash','published_head','actor_hash','session_hash',
            'maintenance_epoch','created_at','expires_at'}
        if (set(v) not in (fields,fields|{'restore_business_requested'})
                or 'restore_business_requested' in v and type(v['restore_business_requested']) is not bool
                or any(row[k]!=v[k] for k in ('id','key_hash','operation_id','deployment_id'))
                or any(not _digest(v[k]) for k in ('key_hash','publication_hash','published_head','actor_hash','session_hash'))
                or type(v['maintenance_epoch']) is not int or v['maintenance_epoch']<1
                or not _clock(v['created_at']) or not _clock(v['expires_at']) or v['expires_at']!=v['created_at']+EXECUTION
                or row['status'] not in ('queued','expired','rejected','running','needs_recovery','succeeded')
                or (row['status'] in ('queued','expired','rejected') and (row['root_epoch'] is not None or row['token_hash'] is not None))
                or (row['status'] not in ('queued','expired','rejected') and (type(row['root_epoch']) is not int or row['root_epoch']!=v['maintenance_epoch']+1))
                or (row['status']=='running' and not _digest(row['token_hash']))
                or (row['status']!='running' and row['token_hash'] is not None)):
            raise InstallConflict('补偿收尾授权的身份或代次无效。')
        _identity(v['operation_id']);row['input']=v;return row

    def chain(self,db,pub):
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'upgrade_compensation_cleanup_request' not in tables:return pub['root_epoch'],[]
        ids=[r[0] for r in db.execute('SELECT id FROM upgrade_compensation_cleanup_request WHERE operation_id=?',[pub['operation_id']])]
        if len(ids)>64:raise InstallConflict('补偿收尾授权超过有界范围。')
        requests=[self.request(db,i) for i in ids]
        for row in requests:
            v=row['input']
            if (v['publication_hash']!=_hash(pub) or v['published_head']!=pub['published_head']
                    or row['deployment_id']!=pub['deployment_id']):raise InstallConflict('收尾授权不属于该原发布。')
        claimed=sorted((r for r in requests if r['root_epoch'] is not None),key=lambda r:r['root_epoch'])
        epoch=pub['root_epoch']
        for index,row in enumerate(claimed):
            if row['input']['maintenance_epoch']!=epoch:raise InstallConflict('补偿收尾维护代次链缺失或分叉。')
            epoch=row['root_epoch']
            if row['status']=='needs_recovery':
                _,audit=self._read(db.execute('SELECT * FROM upgrade_compensation_cleanup_interruption WHERE request_id=?',[row['id']]).fetchone(),b'interruption')
                if (audit!={'request_id':row['id'],'request_auth':row['authentication'],'operation_id':pub['operation_id'],
                        'publication_hash':_hash(pub),'from_epoch':epoch,'to_epoch':epoch+1,'created_at':audit.get('created_at')}
                        or not _clock(audit['created_at'])):raise InstallConflict('收尾中断代次无法认证。')
                epoch+=1
            elif index!=len(claimed)-1:raise InstallConflict('未完成的收尾授权后存在其他执行。')
        return epoch,claimed

    def items(self,db,pub):
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='upgrade_compensation_cleanup_item'").fetchone() is None:return []
        rows=db.execute('SELECT * FROM upgrade_compensation_cleanup_item WHERE operation_id=? ORDER BY claim_id',[pub['operation_id']]).fetchall()
        manifest={v['claim']['operation_id']:v for v in pub['capacity']};result=[]
        if len(rows)>len(manifest):raise InstallConflict('收尾审计包含未知预算。')
        for raw in rows:
            row,v=self._read(raw,b'item');item=manifest.get(row['claim_id'])
            if item is None:raise InstallConflict('收尾审计不属于发布预算清单。')
            writer=self.request(db,v.get('request_id'));w=writer['input'];claim=item['claim']
            expected={'operation_id':pub['operation_id'],'publication_hash':_hash(pub),'claim_id':claim['operation_id'],
                'claim_epoch':claim['epoch'],'claim_fingerprint':claim['fingerprint'],'budget_hash':_hash(item['budget']),
                'request_id':writer['id'],'request_auth':writer['authentication'],'root_epoch':writer['root_epoch'],
                'actor_hash':w['actor_hash'],'session_hash':w['session_hash'],'created_at':v.get('created_at')}
            if (v!=expected or writer['operation_id']!=pub['operation_id'] or w['publication_hash']!=_hash(pub)
                    or type(v.get('claim_epoch')) is not int or type(v.get('root_epoch')) is not int
                    or writer['status'] not in ('running','needs_recovery','succeeded')
                    or not _clock(v['created_at']) or not w['created_at']<=v['created_at']<w['expires_at']):
                raise InstallConflict('预算完成审计不属于原预算和实际收尾人员。')
            result.append(v)
        return result

    def completed(self,db,pub):
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='upgrade_compensation_cleanup_completion'").fetchone() is None:return None
        raw=db.execute('SELECT * FROM upgrade_compensation_cleanup_completion WHERE operation_id=?',[pub['operation_id']]).fetchone()
        if raw is None:return None
        _,v=self._read(raw,b'completion');epoch,chain=self.chain(db,pub);items=self.items(db,pub)
        writer=chain[-1] if chain else None
        expected={'operation_id':pub['operation_id'],'publication_hash':_hash(pub),'published_head':pub['published_head'],
            'version_root_epoch':pub['root_epoch'],'maintenance_epoch':epoch,'request_id':writer['id'] if writer else None,
            'request_auth':writer['authentication'] if writer else None,'items_hash':_hash(items),'created_at':v.get('created_at')}
        if (v!=expected or writer is None or writer['status']!='succeeded'
                or epoch!=writer['root_epoch'] or len(items)!=len(pub['capacity'])
                or not _clock(v['created_at']) or not writer['input']['created_at']<=v['created_at']<writer['input']['expires_at']):
            raise InstallConflict('补偿收尾未具备全部预算与维护完成凭据。')
        from .compensation_business_steps import CompensationBusinessRecords
        # This method has authenticated the historical completion and writer;
        # metadata-only census readers intentionally have no runtime catalog.
        # Live admission/execution still call ready(), with its capability gate.
        if not CompensationBusinessRecords(self.queue).restoration_fact(db,pub):
            raise InstallConflict('补偿收尾完成缺少原业务恢复凭据。')
        from .compensation_business_capacity import all_complete
        if not all_complete(CompensationBusinessRecords(self.queue),db,pub):raise InstallConflict('补偿业务子任务容量尚未审计完成。')
        return v


def compensation_cleanup_epoch(queue,db,version):
    """Authenticated starting epoch after cleanup, before no-execution chains."""
    from .compensated_versions import records
    if version.generation_id not in records(queue.versions,db,version.deployment_id):return None
    reader=CleanupRecords(queue);pub=reader.publication(db,version.generation_id);done=reader.completed(db,pub)
    return done['maintenance_epoch'] if done is not None else version.root_epoch


def compensation_cleanup_pending(queue,db,version):
    from .compensated_versions import records
    if version.generation_id not in records(queue.versions,db,version.deployment_id):return False
    reader=CleanupRecords(queue);return reader.completed(db,reader.publication(db,version.generation_id)) is None


class CompensationCleanupRequests:
    def __init__(self,queue):
        self.queue,self.store=queue,queue.store;self.records=CleanupRecords(queue)
        with self.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS upgrade_compensation_business_step(
                operation_id TEXT NOT NULL,writer_id TEXT NOT NULL,action TEXT NOT NULL,
                document TEXT NOT NULL,authentication TEXT NOT NULL,container_id TEXT,observation_auth TEXT,
                result_doc TEXT,result_auth TEXT,PRIMARY KEY(operation_id,writer_id,action))''')
            db.execute('''CREATE TABLE IF NOT EXISTS upgrade_compensation_business_discovery(
                operation_id TEXT NOT NULL,writer_id TEXT NOT NULL,action TEXT NOT NULL,
                document TEXT NOT NULL,authentication TEXT NOT NULL,PRIMARY KEY(operation_id,writer_id,action))''')
            db.execute('''CREATE TABLE IF NOT EXISTS upgrade_compensation_business_capacity_completion(
                operation_id TEXT NOT NULL,writer_id TEXT NOT NULL,action TEXT NOT NULL,
                document TEXT NOT NULL,authentication TEXT NOT NULL,PRIMARY KEY(operation_id,writer_id,action))''')
            db.execute('''CREATE TABLE IF NOT EXISTS upgrade_compensation_cleanup_request(
                id TEXT PRIMARY KEY,key_hash TEXT NOT NULL UNIQUE,operation_id TEXT NOT NULL,deployment_id TEXT NOT NULL,
                document TEXT NOT NULL,authentication TEXT NOT NULL,status TEXT NOT NULL,
                root_epoch INTEGER,token_hash TEXT)''')
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_active_compensation_cleanup ON upgrade_compensation_cleanup_request(deployment_id) WHERE status IN ('queued','running')")
            db.execute('''CREATE TABLE IF NOT EXISTS upgrade_compensation_cleanup_interruption(
                request_id TEXT PRIMARY KEY,document TEXT NOT NULL,authentication TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS upgrade_compensation_cleanup_item(
                operation_id TEXT NOT NULL,claim_id TEXT NOT NULL,document TEXT NOT NULL,authentication TEXT NOT NULL,
                PRIMARY KEY(operation_id,claim_id))''')
            db.execute('''CREATE TABLE IF NOT EXISTS upgrade_compensation_cleanup_completion(
                operation_id TEXT PRIMARY KEY,document TEXT NOT NULL,authentication TEXT NOT NULL)''')

    def _root(self,db,pub):
        version=ApplicationVersion(**pub['version']);identity=version.restore_id or pub['original_id']
        root=db.execute('SELECT * FROM maintenance_operation WHERE id=?',[identity]).fetchone()
        if root is None or root['kind']!=('restore' if version.restore_id else 'upgrade'):raise InstallConflict('补偿收尾维护来源缺失。')
        return identity,dict(root),version

    def _state(self,db,pub,actor,session):
        head=self.queue._head(db,pub['deployment_id']);root_id,root,version=self._root(db,pub)
        self.queue.authorize(db,ApplicationVersion(**head['version']),actor,session,write=True)
        if self.queue.authority is not None:
            self.queue.authority.require_intent(db,ApplicationVersion(**head['version']),actor,session,
                action='cleanup',target_release=head['version']['release_digest'],original_id=pub['original_id'])
        from .compensation_business_steps import CompensationBusinessRecords
        if not CompensationBusinessRecords(self.queue).ready(db,pub):
            if self.queue.authority is None:raise PermissionError('恢复原业务需要独立Root范围。')
            self.queue.authority.require_intent(db,ApplicationVersion(**head['version']),actor,session,
                action='restore_business',target_release=head['version']['release_digest'],original_id=pub['original_id'])
        epoch,_=self.records.chain(db,pub)
        if (head['fingerprint']!=pub['published_head'] or self.records.completed(db,pub) is not None
                or root['state']!=('awaiting_cutover' if version.restore_id else 'needs_recovery')
                or root['phase']!='compensation_cleanup_pending' or root['token_hash'] is not None or root['epoch']!=epoch):
            raise InstallConflict('该发布不是当前待收尾维护，或维护代次变化。')
        return root_id,root,version

    def maintenance_epoch(self,operation,*,actor_digest,session_digest):
        BackupRequests._bindings(actor_digest,session_digest)
        with self.store._write() as db:
            pub=self.records.publication(db,operation)
            return self._state(db,pub,actor_digest,session_digest)[1]['epoch']

    @staticmethod
    def _public(row):return {k:row[k] for k in ('id','operation_id','deployment_id','status','root_epoch')}

    def get(self,identity,*,actor_digest,session_digest):
        BackupRequests._bindings(actor_digest,session_digest)
        with self.store._write() as db:
            row=self.records.request(db,identity);pub=self.records.publication(db,row['operation_id'])
            head=self.queue._head(db,pub['deployment_id'])
            self.queue.authorize(db,ApplicationVersion(**head['version']),actor_digest,session_digest,write=False)
            self.records.chain(db,pub)
            if row['status']=='succeeded' and self.records.completed(db,pub) is None:raise InstallConflict('缺少原收尾完成凭据。')
            return self._public(row)

    def by_key(self,key,operation,*,actor_digest,session_digest):
        BackupRequests._bindings(actor_digest,session_digest)
        key=BackupRequests._key(key);_identity(operation)
        with self.store._write() as db:
            found=db.execute('SELECT id FROM upgrade_compensation_cleanup_request WHERE key_hash=?',[key]).fetchone()
            if found is None:return None
            row=self.records.request(db,found['id']);value=row['input']
            pub=self.records.publication(db,row['operation_id']);head=self.queue._head(db,pub['deployment_id'])
            self.queue.authorize(db,ApplicationVersion(**head['version']),actor_digest,session_digest,write=False)
            if (row['operation_id'],value['actor_hash'],value['session_hash'])!=(operation,actor_digest,session_digest):
                raise InstallConflict('收尾key不属于此原操作和会话。')
            self.records.chain(db,pub)
            if row['status']=='succeeded' and self.records.completed(db,pub) is None:
                raise InstallConflict('缺少原收尾完成凭据。')
            return self._public(row)

    def expire_queued(self):
        with self.store._write() as db:
            for raw in db.execute("SELECT id FROM upgrade_compensation_cleanup_request WHERE status='queued'").fetchall():
                row=self.records.request(db,raw[0]);v=row['input']
                if time.time()>=min(v['expires_at'],v['created_at']+ADMISSION):
                    db.execute("UPDATE upgrade_compensation_cleanup_request SET status='expired' WHERE id=?",[row['id']])

    def submit(self,key,operation,*,expected_epoch,actor_digest,session_digest,confirmation):
        BackupRequests._bindings(actor_digest,session_digest);key=BackupRequests._key(key);_identity(operation)
        if confirmation not in ('FINISH PUBLISHED COMPENSATION','RESTORE BUSINESS AND FINISH COMPENSATION') or type(expected_epoch) is not int or expected_epoch<1:
            raise ValueError('收尾需要明确原发布和当前维护代次。')
        self.expire_queued()
        with self.store._write() as db:
            pub=self.records.publication(db,operation)
            old=db.execute('SELECT id FROM upgrade_compensation_cleanup_request WHERE key_hash=?',[key]).fetchone()
            if old:
                row=self.records.request(db,old[0]);v=row['input'];head=self.queue._head(db,pub['deployment_id'])
                self.queue.authorize(db,ApplicationVersion(**head['version']),actor_digest,session_digest,write=False)
                if (row['operation_id'],v['actor_hash'],v['session_hash'],v['maintenance_epoch'],v['publication_hash'])!=(operation,actor_digest,session_digest,expected_epoch,_hash(pub)):
                    raise InstallConflict('收尾key已绑定其他人员、原发布或维护代次。')
                return self._public(row)
            _,root,_=self._state(db,pub,actor_digest,session_digest)
            from .compensation_business_steps import CompensationBusinessRecords
            restore=not CompensationBusinessRecords(self.queue).ready(db,pub)
            expected='RESTORE BUSINESS AND FINISH COMPENSATION' if restore else 'FINISH PUBLISHED COMPENSATION'
            if confirmation!=expected:raise ValueError('需要明确确认恢复原业务，不能使用仅收尾的旧确认。')
            if root['epoch']!=expected_epoch:raise InstallConflict('收尾维护代次已变化。')
            if db.execute("SELECT 1 FROM upgrade_compensation_cleanup_request WHERE deployment_id=? AND status IN ('queued','running')",[pub['deployment_id']]).fetchone():
                raise InstallConflict('原部署已有收尾授权，先核对原请求。')
            if db.execute('SELECT count(*) FROM upgrade_compensation_cleanup_request WHERE operation_id=?',[operation]).fetchone()[0]>=64:
                raise InstallConflict('收尾授权已达有界上限。')
            now=time.time();identity=str(uuid.uuid4())
            v={'id':identity,'key_hash':key,'operation_id':operation,'deployment_id':pub['deployment_id'],
                'publication_hash':_hash(pub),'published_head':pub['published_head'],'actor_hash':actor_digest,'session_hash':session_digest,
                'maintenance_epoch':expected_epoch,'created_at':now,'expires_at':now+EXECUTION}
            v['restore_business_requested']=restore
            doc=_encoded(v).decode()
            db.execute("INSERT INTO upgrade_compensation_cleanup_request VALUES(?,?,?,?,?,?,'queued',NULL,NULL)",
                [identity,key,operation,pub['deployment_id'],doc,self.records.mac(b'request',doc)])
            return self._public(self.records.request(db,identity))

    def claim(self,identity,*,permit):
        if not isinstance(permit,OperationPermit) or permit.coordinator is not self.queue.coordinator:raise ValueError('需要同一部署互斥授权。')
        permit.check(self.store);self.expire_queued()
        with self.store._write() as db:
            row=self.records.request(db,identity);v=row['input'];pub=self.records.publication(db,row['operation_id'])
            root_id,root,_=self._state(db,pub,v['actor_hash'],v['session_hash'])
            if row['status']!='queued' or root['epoch']!=v['maintenance_epoch'] or time.time()>=min(v['expires_at'],v['created_at']+ADMISSION):
                raise InstallConflict('收尾授权已领取、过期或代次变化。')
            token=secrets.token_urlsafe(32);digest=hashlib.sha256(token.encode()).hexdigest();epoch=root['epoch']+1
            db.execute("UPDATE upgrade_compensation_cleanup_request SET status='running',root_epoch=?,token_hash=? WHERE id=?",[epoch,digest,identity])
            db.execute("UPDATE maintenance_operation SET state='running',phase='compensation_cleanup',epoch=?,token_hash=?,updated_at=? WHERE id=?",[epoch,digest,time.time(),root_id])
            row=self.records.request(db,identity)
        return CleanupExecution(self,row,token,permit)

    def _interrupt(self,db,identity):
        row=self.records.request(db,identity)
        if row['status']!='running':return False
        pub=self.records.publication(db,row['operation_id']);root_id,root,version=self._root(db,pub)
        if (root['state'],root['phase'],root['epoch'],root['token_hash'])!=('running','compensation_cleanup',row['root_epoch'],row['token_hash']):
            raise InstallConflict('原收尾工作与Root授权边界不同，未改变其他维护。')
        value={'request_id':identity,'request_auth':row['authentication'],'operation_id':pub['operation_id'],
            'publication_hash':_hash(pub),'from_epoch':root['epoch'],'to_epoch':root['epoch']+1,'created_at':time.time()}
        doc=_encoded(value).decode()
        db.execute('INSERT INTO upgrade_compensation_cleanup_interruption VALUES(?,?,?)',[identity,doc,self.records.mac(b'interruption',doc)])
        db.execute("UPDATE upgrade_compensation_cleanup_request SET status='needs_recovery',token_hash=NULL WHERE id=?",[identity])
        db.execute("UPDATE maintenance_operation SET state=?,phase='compensation_cleanup_pending',epoch=epoch+1,token_hash=NULL,updated_at=? WHERE id=?",
            ['awaiting_cutover' if version.restore_id else 'needs_recovery',time.time(),root_id])
        return True

    def interrupt_running(self):
        # Trusted startup hook called only by the OS-leased deployment agent.
        with self.store._write() as db:
            ids=[r[0] for r in db.execute("SELECT id FROM upgrade_compensation_cleanup_request WHERE status='running'")]
            return sum(self._interrupt(db,identity) for identity in ids)

    def _record_item(self,execution,pub,item):
        with self.store._write() as db:
            row,now=execution._current(db)
            if now!=pub:raise InstallConflict('记录预算完成时原发布变化。')
            existing=self.records.items(db,pub);claim=item['claim']
            if any(v['claim_id']==claim['operation_id'] for v in existing):return
            v={'operation_id':pub['operation_id'],'publication_hash':_hash(pub),'claim_id':claim['operation_id'],
                'claim_epoch':claim['epoch'],'claim_fingerprint':claim['fingerprint'],'budget_hash':_hash(item['budget']),
                'request_id':row['id'],'request_auth':row['authentication'],'root_epoch':row['root_epoch'],
                'actor_hash':row['input']['actor_hash'],'session_hash':row['input']['session_hash'],'created_at':time.time()}
            doc=_encoded(v).decode()
            db.execute('INSERT INTO upgrade_compensation_cleanup_item VALUES(?,?,?,?)',[pub['operation_id'],claim['operation_id'],doc,self.records.mac(b'item',doc)])

    def _reject_unclaimed(self,expected):
        with self.store._write() as db:
            current=self.records.request(db,expected['id'])
            if current['status']=='expired' and current['authentication']==expected['authentication']:
                return self._public(current)
            if current!=expected or current['status']!='queued':
                raise InstallConflict('原收尾授权已经变化，未拒绝其他任务。')
            db.execute("UPDATE upgrade_compensation_cleanup_request SET status='rejected' WHERE id=?",[current['id']])
            return self._public(self.records.request(db,current['id']))|{'error_code':'admission_rejected'}

    def run_next(self,inspector):
        """Private worker entry; same Root permit and original cleanup engine."""
        from .restored_upgrade_inspector import RestoredDeploymentInspector
        if not isinstance(inspector,RestoredDeploymentInspector) or inspector.coordinator is not self.queue.coordinator:
            raise ValueError('收尾调度需要同一部署的完整资源检查器。')
        self.expire_queued()
        with self.queue.coordinator.exclusive_operation() as permit:
            with self.store._write() as db:
                candidate=db.execute("SELECT id FROM upgrade_compensation_cleanup_request WHERE status='queued' ORDER BY rowid LIMIT 1").fetchone()
                if candidate is None:return None
                row=self.records.request(db,candidate['id'])
            try:
                execution=self.claim(row['id'],permit=permit)
            except (ValueError,PermissionError):
                return self._reject_unclaimed(row)
            try:
                return self.run(execution,inspector)
            except Exception:
                with self.store._write() as db:
                    current=self.records.request(db,row['id'])
                    if current['status']=='succeeded':
                        pub=self.records.publication(db,current['operation_id'])
                        if self.records.completed(db,pub) is None:
                            raise InstallConflict('收尾状态缺少对应完成凭据。')
                        return self._public(current)
                    if current['status']=='running':
                        self._interrupt(db,current['id'])
                        current=self.records.request(db,current['id'])
                    if current['status']!='needs_recovery':
                        raise InstallConflict('原收尾执行结果未知，未改写其他状态。')
                    return self._public(current)|{'error_code':'cleanup_interrupted'}

    def _observe(self,execution,inspector,version,pub):
        proof=inspector.inspect(version,permit=execution.permit)
        if proof.head_fingerprint!=pub['published_head'] or proof.components.version!=version:
            raise InstallConflict('收尾观察没有核对该精确当前版本。')
        execution.check();return proof

    def run(self,execution,inspector):
        from .restored_upgrade_inspector import RestoredDeploymentInspector
        if (not isinstance(execution,CleanupExecution) or execution.requests is not self
                or not isinstance(inspector,RestoredDeploymentInspector) or inspector.coordinator is not self.queue.coordinator):
            raise ValueError('补偿收尾需要专用执行身份与同部署的完整资源检查器。')
        try:
            with self.store._write() as db:
                row=self.records.request(db,execution.row['id']);pub=self.records.publication(db,row['operation_id'])
                done=self.records.completed(db,pub)
            if done is not None:return self.get(row['id'],actor_digest=row['input']['actor_hash'],session_digest=row['input']['session_hash'])
            execution.check();version=ApplicationVersion(**pub['version']);ledger=self.queue.coordinator.capacity
            if ledger is None:raise CapacityError('补偿收尾缺少原容量账本。')
            from .compensation_business_discovery import confirm as discover_business
            discover_business(execution,inspector)
            observed=self._observe(execution,inspector,version,pub)
            from .compensation_business_steps import CompensationBusinessRecords,CompensationBusinessSteps
            from .published_business_steps import restore_original_business
            with self.store._write() as db:
                execution._current(db);ready=CompensationBusinessRecords(self.queue).ready(db,pub)
            if not ready:
                steps=CompensationBusinessSteps(execution,components=observed.components)
                restore_original_business(steps,steps.environment,verify=lambda:self._observe(execution,inspector,version,pub))
            with self.store._write() as db:
                execution._current(db);children=CompensationBusinessRecords(self.queue).rows(db,pub)
            if children:
                from .compensation_business_capacity import finish_children
                steps=CompensationBusinessSteps(execution,components=observed.components)
                finish_children(execution,steps,verify=lambda:self._observe(execution,inspector,version,pub))
            with self.store._write() as db:
                audited={v['claim_id'] for v in self.records.items(db,pub)}
            # Finish the original peak last. All per-child work is already
            # physically quiescent; the healthy current app is not stopped.
            for item in sorted(pub['capacity'],key=lambda x:(x['kind']=='original',x['claim']['operation_id'])):
                execution.check();claim=item['claim'];plan=json.loads(claim['plan'])
                registry=StorageRegistry(pub['deployment_id'],{k:Path(v['path']) for k,v in plan['roots'].items()})
                with ledger._write() as db:
                    ledger._metadata(db);raw=db.execute('SELECT * FROM capacity_claim WHERE operation_id=?',[claim['operation_id']]).fetchone()
                    if raw is None or any(raw[k]!=v for k,v in claim.items() if k not in ('state','cursor')):
                        raise CapacityError('收尾原预算身份或归属变化。')
                completed=ledger.completed(claim['operation_id'],pub['deployment_id'],epoch=claim['epoch'])
                if claim['operation_id'] in audited and not completed:raise CapacityError('已审计的原预算重新开启，不能再次收尾。')
                if not completed:
                    # Fresh query-only Root authority at the host commit
                    # boundary; never acquire the Root writer from this lock.
                    ledger.complete_verified(registry,claim['operation_id'],claim['epoch'],item['budget'],
                        check_current=execution.authority_boundary)
                self._record_item(execution,pub,item)
            self._observe(execution,inspector,version,pub)
            with self.store._write() as db:
                row,latest=execution._current(db);items=self.records.items(db,latest)
                if latest!=pub or len(items)!=len(pub['capacity']):raise InstallConflict('原清单尚未全部结束。')
                root_id,_,_=self._root(db,pub)
                v={'operation_id':pub['operation_id'],'publication_hash':_hash(pub),'published_head':pub['published_head'],
                    'version_root_epoch':pub['root_epoch'],'maintenance_epoch':row['root_epoch'],'request_id':row['id'],
                    'request_auth':row['authentication'],'items_hash':_hash(items),'created_at':time.time()}
                doc=_encoded(v).decode()
                db.execute('INSERT INTO upgrade_compensation_cleanup_completion VALUES(?,?,?)',[pub['operation_id'],doc,self.records.mac(b'completion',doc)])
                db.execute("UPDATE upgrade_compensation_cleanup_request SET status='succeeded',token_hash=NULL WHERE id=?",[row['id']])
                db.execute('UPDATE maintenance_operation SET state=?,phase=?,token_hash=NULL,updated_at=? WHERE id=?',
                    ['awaiting_cutover' if version.restore_id else 'succeeded','local_ready' if version.restore_id else 'complete',time.time(),root_id])
            return self.get(row['id'],actor_digest=row['input']['actor_hash'],session_digest=row['input']['session_hash'])
        except Exception:
            with self.store._write() as db:
                current=self.records.request(db,execution.row['id'])
                if (current['status']=='running' and current['root_epoch']==execution.row['root_epoch']
                        and hmac.compare_digest(current['token_hash'] or '',hashlib.sha256(execution.token.encode()).hexdigest())):
                    self._interrupt(db,execution.row['id'])
            raise


class CleanupExecution:
    """Finish exact budgets; business restoration needs an additional scope."""
    def __init__(self,requests,row,token,permit):self.requests,self.row,self.token,self.permit=requests,row,token,permit

    def _current(self,db):
        r=self.requests;self.permit.check(r.store);row=r.records.request(db,self.row['id']);v=row['input']
        pub=r.records.publication(db,row['operation_id']);head=r.queue._head(db,row['deployment_id'])
        r.queue.authorize(db,ApplicationVersion(**head['version']),v['actor_hash'],v['session_hash'],write=True)
        if r.queue.authority is not None:
            r.queue.authority.require_intent(db,ApplicationVersion(**head['version']),v['actor_hash'],v['session_hash'],
                action='cleanup',target_release=head['version']['release_digest'],original_id=pub['original_id'])
        _,root,_=r._root(db,pub)
        if (row['status']!='running' or row['root_epoch']!=self.row['root_epoch']
                or not hmac.compare_digest(row['token_hash'] or '',hashlib.sha256(self.token.encode()).hexdigest())
                or head['fingerprint']!=v['published_head'] or v['publication_hash']!=_hash(pub)
                or time.time()>=v['expires_at'] or r.records.chain(db,pub)[0]!=row['root_epoch']
                or (root['state'],root['phase'],root['epoch'],root['token_hash'])!=('running','compensation_cleanup',row['root_epoch'],row['token_hash'])):
            raise InstallConflict('原收尾授权已过期、中断、撤权或指向其他维护代次。')
        return row,pub

    def check(self):
        with self.requests.store._write() as db:return self._current(db)[0]

    def authority_boundary(self):
        return self._authority_boundary(require_children=True)

    def business_capacity_boundary(self):
        return self._authority_boundary(require_children=False)

    def _authority_boundary(self,*,require_children):
        r=self.requests;self.permit.check(r.store)
        db=sqlite3.connect(r.store.path.as_uri()+'?mode=ro',uri=True,timeout=3);db.row_factory=sqlite3.Row
        try:
            db.execute('PRAGMA query_only=ON');db.execute('BEGIN')
            self._current(db)
            from .compensation_business_steps import CompensationBusinessRecords
            pub=self.requests.records.publication(db,self.row['operation_id'])
            if not CompensationBusinessRecords(self.requests.queue).ready(db,pub):
                raise InstallConflict('原业务尚未恢复，不能释放补偿容量。')
            if require_children:
                from .compensation_business_capacity import all_complete
                if not all_complete(CompensationBusinessRecords(self.requests.queue),db,pub):
                    raise InstallConflict('原业务子任务预算未闭合，不能释放原补偿容量。')
        finally:db.close()
