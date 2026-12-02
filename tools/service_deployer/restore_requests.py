"""Durable restore admission and worker fencing, outside the business PG.

RPC never executes restore, decrypts an archive, or accepts target paths. A real
deployment adapter is required before offering new work. Verified restoration
ends awaiting_activation, still holding the shared maintenance boundary.
"""
import hashlib
import hmac
import json
import math
import re
import time

from .backup_requests import BackupRequests, _encoded, _identity
from .backup_state import MaintenanceStore
from .restore_contract import RestoreBinding
from .state import InstallConflict


class RestoreRequests:
    def __init__(self, coordinator, sources, targets, adapter=None):
        self.coordinator, self.store = coordinator, coordinator.store
        self.sources, self.targets, self.adapter = sources, targets, adapter
        self.journal = MaintenanceStore(self.store)
        with self.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS restore_request(
                id TEXT PRIMARY KEY,key_hash TEXT NOT NULL UNIQUE,installation_id TEXT NOT NULL,
                source_backup_id TEXT NOT NULL,target_id TEXT NOT NULL,source_doc TEXT NOT NULL,
                target_doc TEXT NOT NULL,adapter_hash TEXT NOT NULL,actor_hash TEXT NOT NULL,
                session_hash TEXT NOT NULL,input_hash TEXT NOT NULL,created_at REAL NOT NULL,
                result_doc TEXT,result_hash TEXT)''')
            db.execute('CREATE INDEX IF NOT EXISTS restore_history ON restore_request(installation_id,created_at DESC,id DESC)')

    def _hash(self, body):
        return hmac.digest(self.coordinator.key, b'restore-control-v1\0' + _encoded(body), 'sha256').hex()

    def _adapter_hash(self):
        value = getattr(self.adapter, 'binding_digest', None)
        if not isinstance(value, str) or not re.fullmatch('[a-f0-9]{64}', value):
            raise ValueError('恢复执行器尚无批准的私有策略关联。')
        return value

    def _authenticated(self, row):
        if row is None:
            raise InstallConflict('恢复任务不存在。')
        row = dict(row)
        body = {key: value for key, value in row.items() if key not in ('input_hash', 'result_doc', 'result_hash')}
        if not hmac.compare_digest(self._hash(body), row['input_hash']):
            raise InstallConflict('原恢复来源、目标或授权关联无法验证。')
        return row

    def _bound(self, row, actor_digest, session_digest):
        BackupRequests._bindings(actor_digest, session_digest)
        if (row is None or not hmac.compare_digest(row['actor_hash'], actor_digest)
                or not hmac.compare_digest(row['session_hash'], session_digest)):
            raise InstallConflict('恢复任务不属于当前部署授权身份和会话。')
        return self._authenticated(row)

    def _public(self, row):
        row = self._authenticated(row)
        with self.store._write() as db:
            current = self._authenticated(db.execute('SELECT * FROM restore_request WHERE id=?', [row['id']]).fetchone())
            if current['input_hash'] != row['input_hash']:
                raise InstallConflict('原恢复任务关联已变化。')
            state = self.journal._public(db.execute('SELECT * FROM maintenance_operation WHERE id=?', [row['id']]).fetchone())
        result = None
        if current['result_doc'] is not None:
            if not hmac.compare_digest(self._hash({'input_hash': current['input_hash'], 'result_doc': current['result_doc']}),
                                       current['result_hash'] or ''):
                raise InstallConflict('恢复完成凭据无法验证。')
            result = self._checked_result(current, json.loads(current['result_doc']))
        if state['state'] == 'awaiting_activation' and result is None:
            raise InstallConflict('恢复待激活状态缺少已验证凭据。')
        target = json.loads(current['target_doc'])
        return {**state, 'status': state['state'], 'installation_id': current['installation_id'],
                'source_backup_id': current['source_backup_id'], 'target_id': current['target_id'],
                'deployment_id': target['deployment_id'], 'created_at': current['created_at'],
                'service_operation_id': result['operation']['id'] if result else None}

    def get(self, identity, *, actor_digest, session_digest):
        with self.store._write() as db:
            row = db.execute('SELECT * FROM restore_request WHERE id=?', [_identity(identity)]).fetchone()
        return self._public(self._bound(row, actor_digest, session_digest))

    def by_key(self, request_key, *, actor_digest, session_digest):
        BackupRequests._bindings(actor_digest, session_digest)
        key = BackupRequests._key(request_key)
        with self.store._write() as db:
            row = db.execute('SELECT * FROM restore_request WHERE key_hash=?', [key]).fetchone()
        return self._public(self._bound(row, actor_digest, session_digest)) if row is not None else None

    def _record(self,identity):
        """Trusted deployment-side lookup; never a user identity bypass API."""
        with self.store._write() as db:
            row=self._authenticated(db.execute('SELECT * FROM restore_request WHERE id=?',[_identity(identity)]).fetchone())
        self.sources.scope(row['installation_id'])
        return row

    def record(self, identity, installation_id, *, actor_digest, session_digest):
        """Read-only metadata for an authorized deployment peer's current session.

        Original creation authority is immutable; this does not grant permission
        to replay, continue, or activate a task from another session.
        """
        BackupRequests._bindings(actor_digest,session_digest)
        self.sources.scope(installation_id)
        with self.store._write() as db:
            row=db.execute('SELECT * FROM restore_request WHERE id=? AND installation_id=?',
                           [_identity(identity),installation_id]).fetchone()
        row=self._authenticated(row)
        return {**self._public(row),'origin_current_session':row['actor_hash']==actor_digest and row['session_hash']==session_digest}

    def records(self, installation_id, *, cursor, actor_digest, session_digest):
        BackupRequests._bindings(actor_digest,session_digest)
        self.sources.scope(installation_id)
        condition='';values=[installation_id]
        with self.store._write() as db:
            if cursor is not None:
                anchor=db.execute('SELECT created_at FROM restore_request WHERE id=? AND installation_id=?',
                                  [_identity(cursor),installation_id]).fetchone()
                if anchor is None:raise InstallConflict('还原历史游标不属于当前安装。')
                condition=' AND (created_at<? OR (created_at=? AND id<?))'
                values += [anchor['created_at'],anchor['created_at'],cursor]
            rows=db.execute('SELECT id FROM restore_request WHERE installation_id=?'+condition+
                            ' ORDER BY created_at DESC,id DESC LIMIT 26',values).fetchall()
            active=db.execute("""SELECT r.id FROM restore_request r JOIN maintenance_operation m ON m.id=r.id
                WHERE r.installation_id=? AND m.state!='succeeded' ORDER BY r.created_at,r.id LIMIT 1""",[installation_id]).fetchone()
        records=[self.record(row['id'],installation_id,actor_digest=actor_digest,session_digest=session_digest) for row in rows[:25]]
        return {'records':records,'next_cursor':records[-1]['id'] if len(rows)>25 else None,
                'active_restore_id':active['id'] if active else None}

    def capability(self, source_backup_id):
        _identity(source_backup_id)
        targets = []
        if self.adapter is not None and self.targets.rows:
            try:
                self._adapter_hash(); source = self.sources.resolve(source_backup_id)
                excluded=self.sources.source_paths(source_backup_id)
                for row in self.targets.catalog():
                    try:
                        snapshot=self.targets.snapshot(row['id'],excluded_paths=excluded)
                        if self.adapter.supported(source,snapshot):targets.append(row)
                    except (ValueError,OSError):
                        # An approval is not proof that this target is still
                        # empty/mounted/accessible. Never offer an occupied copy.
                        continue
            except (ValueError, OSError):
                pass
        supported=bool(targets)
        return {'supported': supported, 'protocol': 1, 'asynchronous': True, 'source_backup_id': source_backup_id,
                'targets': targets, 'reason': '' if supported else 'source_or_executor_unavailable'}

    def submit(self, request_key, source_backup_id, target_id, *, actor_digest, session_digest):
        BackupRequests._bindings(actor_digest, session_digest)
        key = BackupRequests._key(request_key); _identity(source_backup_id)
        old = self.by_key(request_key, actor_digest=actor_digest, session_digest=session_digest)
        if old is not None:
            if old['source_backup_id'] != source_backup_id or old['target_id'] != target_id:
                raise InstallConflict('同一恢复请求不能换用来源或目标。')
            return old
        adapter_hash = self._adapter_hash()
        source = self.sources.resolve(source_backup_id)
        target = self.targets.snapshot(target_id, excluded_paths=self.sources.source_paths(source_backup_id))
        if not self.adapter.supported(source, target):
            raise ValueError('此来源或目标尚无批准的恢复执行器。')
        source_doc, target_doc = _encoded(source).decode(), _encoded(target).decode()
        with self.store._write() as db:
            prior = db.execute('SELECT * FROM restore_request WHERE key_hash=?', [key]).fetchone()
            if prior is not None:
                prior = self._bound(prior, actor_digest, session_digest)
                if prior['source_backup_id'] != source_backup_id or prior['target_id'] != target_id:
                    raise InstallConflict('恢复请求已被绑定到另一来源或目标。')
                identity = prior['id']
            else:
                # Root/child completion must still agree under the same lock
                # which reserves maintenance. File/target identities are checked
                # again by the worker; no large file I/O inside this transaction.
                self.sources.check_admission(db, source)
                body = {'key_hash': key, 'installation_id': source['origin_installation_id'],
                        'source_backup_id': source_backup_id, 'target_id': target_id, 'source_doc': source_doc,
                        'target_doc': target_doc, 'adapter_hash': adapter_hash, 'actor_hash': actor_digest,
                        'session_hash': session_digest, 'created_at': time.time()}
                journal = self.journal._create(db, 'restore', 'restore-' + key,
                    {'instance_id': source['business_instance_id'], 'request_digest': self._hash(body)})
                body = {'id': journal['id'], **body}; identity = body['id']
                db.execute('INSERT INTO restore_request VALUES(?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL)',
                           [body[name] for name in (
                               'id','key_hash','installation_id','source_backup_id','target_id','source_doc','target_doc',
                               'adapter_hash','actor_hash','session_hash')] + [self._hash(body), body['created_at']])
        return self.get(identity, actor_digest=actor_digest, session_digest=session_digest)

    def _claim(self):
        with self.store._write() as db:
            row = db.execute('''SELECT r.* FROM maintenance_operation m JOIN restore_request r ON r.id=m.id
                WHERE m.state!='succeeded' AND m.state='queued' LIMIT 1''').fetchone()
        if row is None:
            return None
        row = self._authenticated(row)
        return row, self.journal.claim(row['id'])

    def _checked_result(self, row, result):
        try:
            if not isinstance(result, dict) or set(result) != {'binding', 'operation'}:
                raise ValueError()
            binding = RestoreBinding(**result['binding'])
            source, target = json.loads(row['source_doc']), json.loads(row['target_doc'])
            expected = {key: source[key] for key in ('business_instance_id', 'origin_installation_id', 'source_backup_id',
                                                    'source_deployment_id', 'release_digest')}
            expected.update(restore_request_id=row['id'], deployment_id=target['deployment_id'])
            if any(getattr(binding, key) != value for key, value in expected.items()):
                raise ValueError()
            receipt = result['operation']
            if (not isinstance(receipt, dict) or set(receipt) != {'id','kind','state','phase','epoch','updated_at'}
                    or _identity(receipt['id']) != receipt['id'] or receipt['kind'] != 'restore'
                    or receipt['state'] != 'awaiting_activation' or receipt['phase'] != 'verified'
                    or type(receipt['epoch']) is not int or receipt['epoch'] < 1
                    or type(receipt['updated_at']) not in (int, float) or not math.isfinite(receipt['updated_at'])):
                raise ValueError()
        except (ValueError, TypeError, KeyError):
            raise InstallConflict('恢复执行结果未绑定原任务、来源和目标，未激活业务。') from None
        return result

    def _finish(self, row, token, result):
        result = self._checked_result(row, result) if result is not None else None
        with self.store._write() as db:
            current = self._authenticated(db.execute('SELECT * FROM restore_request WHERE id=?', [row['id']]).fetchone())
            if current['input_hash'] != row['input_hash']:
                raise InstallConflict('原恢复任务关联已变化。')
            self.journal._phase(db, row['id'], token, 'verified' if result else 'inspect_required',
                                state='awaiting_activation' if result else 'needs_recovery')
            if result is not None:
                document = _encoded(result).decode()
                db.execute('UPDATE restore_request SET result_doc=?,result_hash=? WHERE id=?',
                           [document, self._hash({'input_hash': row['input_hash'], 'result_doc': document}), row['id']])

    def run_next(self):
        with self.coordinator.exclusive_operation() as permit:
            claimed = self._claim()
            if claimed is None:
                return None
            row, token = claimed
            try:
                source, target = json.loads(row['source_doc']), json.loads(row['target_doc'])
                self.sources.verify(source)
                self.targets.verify(target, excluded_paths=self.sources.source_paths(row['source_backup_id']))
                if self._adapter_hash() != row['adapter_hash'] or not self.adapter.supported(source, target):
                    raise InstallConflict('恢复执行器的私有策略已变化。')
                result = self.adapter.restore(source, target, row['id'], permit=permit)
                self._finish(row, token, result)
            except Exception:
                self._finish(row, token, None)
            return self.get(row['id'], actor_digest=row['actor_hash'], session_digest=row['session_hash'])

    def reconcile_verified(self,identity,*,expected_epoch,confirmation,actor_digest,session_digest):
        """Explicit bounded completion readback; never restarts restore/jobs.

        The same request remains locked awaiting activation. A signed adapter
        receipt and its exact completed capacity grant must already exist.
        """
        if (confirmation!='RECOVER VERIFIED RESTORE RESULT' or type(expected_epoch) is not int
                or expected_epoch<1):
            raise ValueError('必须确认查回原已完成恢复结果，并提供原任务代次。')
        identity=_identity(identity)
        with self.store._write() as db:
            row=self._bound(db.execute('SELECT * FROM restore_request WHERE id=?',[identity]).fetchone(),
                            actor_digest,session_digest)
        with self.coordinator.exclusive_operation() as permit:
            state=self.journal.get(identity)
            if state['state']=='awaiting_activation':
                return self.get(identity,actor_digest=actor_digest,session_digest=session_digest)
            if state['state']!='needs_recovery' or state['phase']!='inspect_required' or state['epoch']!=expected_epoch:
                raise InstallConflict('原恢复状态或代次已变化，请先查回。')
            reader=getattr(self.adapter,'verified_result',None)
            if self._adapter_hash()!=row['adapter_hash'] or not callable(reader):
                raise InstallConflict('原恢复执行器尚不支持已认证完成结果查回。')
            result=self._checked_result(row,reader(identity,permit=permit))
            document=_encoded(result).decode();permit.check(self.store)
            with self.store._write() as db:
                current=self._bound(db.execute('SELECT * FROM restore_request WHERE id=?',[identity]).fetchone(),
                                    actor_digest,session_digest)
                if current['input_hash']!=row['input_hash']:
                    raise InstallConflict('原恢复关联已变化。')
                changed=db.execute("""UPDATE maintenance_operation SET state='awaiting_activation',phase='verified',
                    epoch=epoch+1,token_hash=NULL,updated_at=? WHERE id=? AND kind='restore'
                    AND state='needs_recovery' AND phase='inspect_required' AND epoch=?""",
                    [time.time(),identity,expected_epoch]).rowcount
                if changed!=1:raise InstallConflict('原恢复代次失效，未补记结果。')
                db.execute('UPDATE restore_request SET result_doc=?,result_hash=? WHERE id=?',
                    [document,self._hash({'input_hash':row['input_hash'],'result_doc':document}),identity])
            return self.get(identity,actor_digest=actor_digest,session_digest=session_digest)

    def _resume_for_deployment(self,identity,*,expected_epoch,actor_digest,session_digest):
        return self._continue_for_deployment(identity,expected_epoch=expected_epoch,actor_digest=actor_digest,
            session_digest=session_digest,method='resume_created',phase='resume_unstarted')

    def _recover_for_deployment(self,identity,*,expected_epoch,actor_digest,session_digest):
        return self._continue_for_deployment(identity,expected_epoch=expected_epoch,actor_digest=actor_digest,
            session_digest=session_digest,method='recover_finished',phase='recover_finished')

    def _reconcile_for_deployment(self,identity,*,expected_epoch,actor_digest,session_digest):
        # Called only by an authenticated OS-leased follow-up queue worker.
        # Creation authority is immutable; current authority lives in that queue.
        return self._continue_for_deployment(identity,expected_epoch=expected_epoch,actor_digest=actor_digest,
            session_digest=session_digest,method='reconcile_original',phase='reconcile_original',reauthorized=True)

    def _continue_for_deployment(self,identity,*,expected_epoch,actor_digest,session_digest,method,phase,reauthorized=False):
        """OS-leased worker only; proof must precede a new original-task claim."""
        identity=_identity(identity)
        if type(expected_epoch) is not int or expected_epoch<1:raise ValueError('原任务代次无效。')
        BackupRequests._bindings(actor_digest,session_digest)
        if reauthorized:
            row=self._record(identity)
        else:
            with self.store._write() as db:
                row=self._bound(db.execute('SELECT * FROM restore_request WHERE id=?',[identity]).fetchone(),actor_digest,session_digest)
        with self.coordinator.exclusive_operation() as permit:
            state=self.journal.get(identity)
            if (state['state']!='needs_recovery' or state['phase']!='inspect_required'
                    or state['epoch']!=expected_epoch or self._adapter_hash()!=row['adapter_hash']):
                raise InstallConflict('原恢复状态、代次或策略已变化。')
            resume=getattr(self.adapter,method,None)
            if not callable(resume):raise InstallConflict('当前执行器不支持所选原任务核对方式。')
            token=None
            def ready():
                nonlocal token
                if token is not None:raise InstallConflict('原还原继续不能重复授权。')
                current=self.journal.get(identity)
                if current['state']!='needs_recovery' or current['phase']!='inspect_required' or current['epoch']!=expected_epoch:
                    raise InstallConflict('原还原代次已变化。')
                token=self.journal._claim(identity,'needs_recovery',phase)
            try:
                result=resume(identity,permit=permit,on_ready=ready)
                if token is None:raise InstallConflict('尚未授权继续原任务。')
                self._finish(row,token,result)
            except Exception:
                if token is not None:self._finish(row,token,None)
                raise InstallConflict('原还原尚不能安全继续，原任务及资源已保留。') from None
            return (self.record(identity,row['installation_id'],actor_digest=actor_digest,session_digest=session_digest)
                    if reauthorized else self.get(identity,actor_digest=actor_digest,session_digest=session_digest))

    def interrupt_running(self):
        """Only after acquiring the real OS AgentLease, never from an RPC."""
        with self.store._write() as db:
            return db.execute('''UPDATE maintenance_operation SET state='needs_recovery',phase='inspect_required',
                epoch=epoch+1,token_hash=NULL,updated_at=? WHERE state='running'
                AND id IN (SELECT id FROM restore_request)''', [time.time()]).rowcount
