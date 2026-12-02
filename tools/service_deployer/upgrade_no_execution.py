"""Explicit root-worker review of an upgrade with zero resource side effects.

This is a worker primitive, not a Web/RPC execution endpoint. The trusted
backend must inspect current native state, all retained resources and mounts.
No inspector means no closure. Mutating/unknown work belongs to a different
recovery path. Review, maintenance cursor and original terminal receipt commit
in one root transaction; application/native history is never rewritten.
"""
import hmac
import json
import time
import uuid

from .application_versions import ApplicationVersion
from .backup_requests import BackupRequests,_encoded,_identity
from .state import InstallConflict
from .upgrade_guard import DeploymentGuard


class UpgradeNoExecution:
    def __init__(self,queue):
        from .application_upgrades import ApplicationUpgradeRequests
        if not isinstance(queue,ApplicationUpgradeRequests):raise ValueError('需要原升级队列。')
        self.queue,self.store=queue,queue.store
        with self.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS application_upgrade_no_execution(
                id TEXT PRIMARY KEY,key_hash TEXT NOT NULL UNIQUE,upgrade_id TEXT NOT NULL UNIQUE,
                document TEXT NOT NULL,authentication TEXT NOT NULL)''')

    def _mac(self,value):return self.queue._mac(b'application-upgrade-no-execution-v1\0',value)

    def _clean(self,db,row,version,*,read_only=False):
        if db.execute('SELECT 1 FROM application_upgrade_step WHERE request_id=?',[row['id']]).fetchone():
            raise InstallConflict('原升级已有资源意图，不能按未执行结束。')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deployment_secret'").fetchone():
            if db.execute('SELECT 1 FROM deployment_secret WHERE label=?',['application-upgrade-env:'+row['id']]).fetchone():
                raise InstallConflict('原升级已有私有环境，必须核对资源准备。')
        ledger=self.queue.coordinator.capacity
        if ledger is None:raise InstallConflict('缺少原主机容量账本，不能证明没有预留。')
        with (ledger._read() if read_only else ledger._write()) as capacity:
            ledger._metadata(capacity)
            if capacity.execute('SELECT 1 FROM capacity_claim WHERE operation_id=?',[row['id']]).fetchone():
                raise InstallConflict('原任务存在容量凭据，不能按未执行结束或直接释放。')

    def _state(self,db,identity,epoch,actor,session):
        row=self.queue._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[identity]).fetchone())
        if row['status']!='needs_recovery' or row['epoch']!=epoch or row['root_epoch'] is None or row['guard_doc'] is None:
            raise InstallConflict('原任务或维护执行代次已变化。')
        head=self.queue._head(db,row['deployment_id']);version=ApplicationVersion(**head['version'])
        if head['fingerprint']!=row['expected_head']:raise InstallConflict('原应用指针已变化。')
        self.queue.authorize(db,version,actor,session,write=True)
        if self.queue.authority is not None:
            self.queue.authority.require_intent(db,version,actor,session,
                action='inspect',target_release=row['target_release'],original_id=identity)
        root_id=version.restore_id or row['id']
        root=db.execute('SELECT kind,state,phase,epoch,token_hash FROM maintenance_operation WHERE id=?',[root_id]).fetchone()
        if (root is None or root['kind']!=('restore' if version.restore_id else 'upgrade')
                or root['state']!='needs_recovery' or root['phase']!='upgrade_inspect_required'
                or root['token_hash'] is not None or root['epoch']<row['root_epoch']):
            raise InstallConflict('原维护边界不允许未执行核对。')
        self._clean(db,row,version)
        return row,head,version,dict(root)

    def finish(self,request_key,upgrade_id,*,expected_epoch,actor_digest,session_digest,confirmation,
               review_authority=None,review_completed=None):
        if confirmation!='FINISH UNEXECUTED UPGRADE' or type(expected_epoch) is not int or expected_epoch<1:
            raise ValueError('必须确认原任务和精确维护代次。')
        BackupRequests._bindings(actor_digest,session_digest)
        if ((review_authority is None)!=(review_completed is None)
                or (review_authority is not None and (not callable(review_authority) or not callable(review_completed)))):
            raise ValueError('异步核对必须成对提供原worker授权与同事务完成记录。')
        identity=_identity(upgrade_id);key=BackupRequests._key(request_key)
        bindings={'key_hash':key,'upgrade_id':identity,'expected_epoch':expected_epoch,
            'actor_hash':actor_digest,'session_hash':session_digest}
        q=self.queue
        with q.coordinator.exclusive_operation() as permit:
            with self.store._write() as db:
                if review_authority is not None:review_authority(db)
                previous=db.execute('SELECT * FROM application_upgrade_no_execution WHERE key_hash=?',[key]).fetchone()
                if previous:
                    document=json.loads(previous['document'])
                    if (not hmac.compare_digest(previous['authentication'],self._mac(document))
                            or any(document.get(k)!=v for k,v in bindings.items())):
                        raise InstallConflict('原核对请求关联不同任务或授权。')
                    head=q._head(db,document['deployment_id'])
                    q.authorize(db,ApplicationVersion(**head['version']),actor_digest,session_digest,write=False)
                    if review_completed is not None:review_completed(db,document['result'])
                    return document['result']
                before=self._state(db,identity,expected_epoch,actor_digest,session_digest)
            row,head,version,root=before
            inspector=q.no_execution_inspector or getattr(q.backend,'inspect_no_execution',None)
            if not callable(inspector):raise InstallConflict('未配置实际原资源核对器。')
            observed=inspector(version,dict(row),permit=permit)
            expected={'head_fingerprint':head['fingerprint'],'container_id':version.container_id,
                'release_digest':version.release_digest,'native_epoch':version.pg_epoch,'resources_unchanged':True}
            if (not isinstance(observed,dict) or observed!=expected
                    or type(observed.get('native_epoch')) is not int or observed.get('resources_unchanged') is not True):
                raise InstallConflict('原容器、数据库或资源未得到未执行证明。')
            permit.check(self.store)
            with self.store._write() as db:
                if review_authority is not None:review_authority(db)
                if self._state(db,identity,expected_epoch,actor_digest,session_digest)!=before:
                    raise InstallConflict('核对期间原维护状态发生变化。')
                epoch=root['epoch']+1
                guard=DeploymentGuard(head['fingerprint'],version.restore_id,epoch)
                result={'id':identity,'status':'not_executed','head_fingerprint':head['fingerprint'],
                    'guard':json.loads(guard.document())}
                receipt={'recovery_id':str(uuid.uuid4()),'from_guard':json.loads(row['guard_doc']),
                    'root_from_epoch':root['epoch'],'result':result,**bindings,
                    'deployment_id':version.deployment_id,'created_at':time.time()}
                body=_encoded(result).decode()
                qresult={'input_hash':row['input_hash'],'result_doc':body}
                db.execute("UPDATE application_upgrade_request SET status='not_executed',phase='not_executed',epoch=epoch+1,token_hash=NULL,result_doc=?,result_hash=?,error_code='',updated_at=? WHERE id=?",
                    [body,q._mac(b'application-upgrade-result-v1\0',qresult),time.time(),identity])
                db.execute('UPDATE maintenance_operation SET state=?,phase=?,epoch=?,token_hash=NULL,updated_at=? WHERE id=?',
                    ['awaiting_cutover' if version.restore_id else 'succeeded','local_ready' if version.restore_id else 'complete',
                     epoch,time.time(),version.restore_id or identity])
                db.execute('INSERT INTO application_upgrade_no_execution VALUES(?,?,?,?,?)',
                    [receipt['recovery_id'],key,identity,_encoded(receipt).decode(),self._mac(receipt)])
                if review_completed is not None:review_completed(db,result)
            return result

    def cursor(self,db,version,head_fingerprint):
        """Verify the complete no-execution chain following this exact app head."""
        epoch=version.root_epoch
        from .compensation_cleanup import compensation_cleanup_epoch
        compensated=compensation_cleanup_epoch(self.queue,db,version)
        if compensated is not None:epoch=compensated
        rows=db.execute("SELECT * FROM application_upgrade_request WHERE deployment_id=? AND expected_head=? AND status IN ('not_executed','aborted')",
            [version.deployment_id,head_fingerprint]).fetchall()
        # Wall clocks can move backwards. Only authenticated monotonic guards
        # establish order; gaps and competing predecessors still fail below.
        entries=[]
        for raw in rows:
            row=self.queue._authenticated(raw)
            entries.append((DeploymentGuard.parse(row['guard_doc']),row))
        entries.sort(key=lambda entry:entry[0].maintenance_epoch)
        for before,row in entries:
            result=self.queue._public(row)['result']
            if row['status']=='aborted':
                from .prepared_upgrade_abort import read_prepared_abort
                receipt=read_prepared_abort(self.queue,db,row['id'])
                after=DeploymentGuard.parse(_encoded(result['guard']).decode())
                capacity=self.queue._capacity_document(row)
                ledger=self.queue.coordinator.capacity
                if (before!=DeploymentGuard(head_fingerprint,version.restore_id,epoch)
                        or after!=DeploymentGuard(head_fingerprint,version.restore_id,receipt['root_from_epoch']+1)
                        or receipt['from_guard']!=json.loads(row['guard_doc'])
                        or type(receipt['root_from_epoch']) is not int or receipt['root_from_epoch']<row['root_epoch']
                        or after.maintenance_epoch<=epoch or result['id']!=row['id'] or result['status']!='aborted'
                        or ledger is None or not ledger.completed(row['id'],version.deployment_id,epoch=capacity['operation_epoch'])):
                    raise InstallConflict('原准备收尾的维护代次或容量凭据无法认证。')
                epoch=after.maintenance_epoch
                continue
            audit=db.execute('SELECT * FROM application_upgrade_no_execution WHERE upgrade_id=?',[row['id']]).fetchone()
            if audit is None:raise InstallConflict('维护代次缺少原未执行审计。')
            receipt=json.loads(audit['document'])
            after=DeploymentGuard.parse(_encoded(result['guard']).decode())
            if (not hmac.compare_digest(audit['authentication'],self._mac(receipt))
                    or receipt.get('result')!=result or receipt.get('upgrade_id')!=row['id']
                    or receipt.get('from_guard')!=json.loads(row['guard_doc'])
                    or result.get('id')!=row['id'] or result.get('status')!='not_executed'
                    or before!=DeploymentGuard(head_fingerprint,version.restore_id,epoch)
                    or after.head_fingerprint!=head_fingerprint or after.maintenance_id!=version.restore_id
                    or type(receipt.get('root_from_epoch')) is not int
                    or receipt['root_from_epoch']<row['root_epoch']
                    or after.maintenance_epoch!=receipt['root_from_epoch']+1
                    or after.maintenance_epoch<=epoch):
                raise InstallConflict('原未执行维护代次链无法认证。')
            epoch=after.maintenance_epoch
        return DeploymentGuard(head_fingerprint,version.restore_id,epoch)
