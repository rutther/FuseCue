"""Trusted agent-only managed recovery; no browser epochs/digests/config accepted.

The same OS-leased InstallCoordinator serializes probes and installation. This
module is deliberately not an RPC by itself; its future callers must authorize
deployment actions and bind actor/session digests. It does not recover arbitrary
early provisioning or external PG/process deployments.
"""
import hashlib
import hmac
import json
import time
import uuid

from .execution_resources import InspectionResources
from .install_contract import recovery_step_document
from .recovery_execution import RecoveryExecution
from .recovery_resources import load_recovery_components,managed_snapshot
from .recovery_reviews import RecoveryReviews,_digest
from .state import InstallConflict


def _resources(snapshot):
    value=json.loads(json.dumps(snapshot))
    for key in ('fingerprint','resource_record_count'):value.pop(key,None)
    # Probe starts/stops are journaled separately. Preserve the exact PG ID and
    # all checked static ownership/mount/environment/network/ledger bindings.
    value['database']['container']={'id':value['database']['container']['id']}
    return value


class ManagedRecoveryProbe:
    def __init__(self,coordinator,operation,release,backend,permit):
        permit.check(coordinator.store)
        self.coordinator,self.operation,self.release,self.backend,self.permit=coordinator,operation,release,backend,permit
        self.store=coordinator.store;self.row=None
        with self.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS recovery_probe (
                id TEXT PRIMARY KEY,operation_id TEXT NOT NULL,epoch INTEGER NOT NULL,
                pg_id TEXT NOT NULL,original_running INTEGER NOT NULL CHECK(original_running IN (0,1)),
                state TEXT NOT NULL CHECK(state IN ('open','closed')),created_at REAL NOT NULL,closed_at REAL)''')
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_open_recovery_probe ON recovery_probe(operation_id) WHERE state='open'")

    def _bind(self):
        self.permit.check(self.store)
        self.snapshot,self.components=load_recovery_components(self.backend,self.operation,self.release)
        self.database,self.service=self.components['database'],self.components['service']

    def _restore(self,row):
        self.permit.check(self.store)
        if row['original_running']:
            status=self.database.status()
            if status.get('container_id')!=row['pg_id'] or status.get('state')!='running':
                raise InstallConflict('原先运行的数据库状态已变化，请核对；未停止或替换。')
        else:self.database.stop_existing(row['pg_id'])
        with self.store._write() as db:
            db.execute("UPDATE recovery_probe SET state='closed',closed_at=? WHERE id=? AND state='open'",[time.time(),row['id']])

    def __enter__(self):
        self._bind()
        with self.store._write() as db:
            previous=db.execute("SELECT * FROM recovery_probe WHERE operation_id=? AND state='open'",[self.operation['id']]).fetchone()
            previous=dict(previous) if previous else None
        if previous:
            if previous['epoch']!=self.operation['epoch'] or previous['pg_id']!=self.snapshot['database']['container']['id']:
                raise InstallConflict('未完成的原数据库探针身份已变化，未接管。')
            self._restore(previous);self._bind()
        pg=self.snapshot['database']['container']
        self.original_running=pg['status']=='running'
        self.row={'id':str(uuid.uuid4()),'operation_id':self.operation['id'],'epoch':self.operation['epoch'],
                  'pg_id':pg['id'],'original_running':int(self.original_running)}
        with self.store._write() as db:
            if db.execute('SELECT count(*) FROM recovery_probe WHERE operation_id=?',[self.operation['id']]).fetchone()[0]>=512:
                raise InstallConflict('恢复探针记录已达到限制，请核对原操作。')
            db.execute("INSERT INTO recovery_probe VALUES(?,?,?,?,?,'open',?,NULL)",
                       [self.row[key] for key in ('id','operation_id','epoch','pg_id','original_running')]+[time.time()])
        try:self.database.start_existing(pg['id'])
        except BaseException:
            self._restore(self.row);raise
        return self

    def __exit__(self,*error):self._restore(self.row)

    def _step(self,action,epoch,*,receipt=None):
        self.permit.check(self.store)
        operation={**self.operation,'epoch':epoch}
        body=recovery_step_document(operation,self.release,action,
            **({'initialization':self.backend.initialization} if action=='review' else {}),
            **({'ticket':receipt} if action=='recover' else {}))
        result=self.backend._management_json(self.service.run_management(('install_step',),self.components['environments'][2],input=body))
        identity={'operation_id':operation['id'],'instance_id':operation['plan']['instance_id'],'release_digest':self.release.digest}
        if (any(result.get(key)!=value for key,value in identity.items()) or result.get('epoch')!=epoch
                or result.get('status')!='completed' or result.get('action')!=action):
            raise InstallConflict('数据库核对响应不属于原任务、发行物或代次。')
        return result

    def observe(self,ceiling,*,receipt=None):
        self.service.execution=InspectionResources(self.store,self.operation,self.permit,receipt=receipt)
        common=self.components['environments'][0]
        payload={'mode':'inspect','operation_id':self.operation['id'],'instance_id':self.operation['plan']['instance_id'],
                 'admin_password':self.components['installation']['postgres_password'],
                 'marker_key':hmac.digest(self.backend.vault.key,('managed-provision:'+self.operation['plan']['instance_id']).encode(),'sha256').hex(),
                 'values':self.components['values']}
        catalog=self.backend._management_json(self.service.run_management(('provision_database',),common,input=json.dumps(payload).encode()))
        detail=catalog.get('inspection',{})
        if (catalog.get('status')!='inspected' or detail.get('ownership')!='owned' or detail.get('quiescent') is not True
                or detail.get('database')!=self.components['values']['database'] or detail.get('sessions')!=[]
                or detail.get('provision_lock_available') is not True):
            raise InstallConflict('原数据库角色、归属或活动核对未通过。')
        observed=self._step('observe',ceiling).get('inspection',{})
        epoch=observed.get('epoch')
        if (type(epoch) is not int or not 1<=epoch<=ceiling
                or any(observed.get(key)!=value for key,value in (
                    ('operation_id',self.operation['id']),('instance_id',self.operation['plan']['instance_id']),('release_digest',self.release.digest)))):
            raise InstallConflict('原数据库实际代次无法核对。')
        review=self._step('review',epoch).get('review',{})
        if (review.get('epoch')!=epoch or type(review.get('migrations_complete')) is not bool
                or review.get('physical_footprint_checked') is not True
                or type(review.get('applied_count')) is not int or review['applied_count']<0
                or review.get('initialization',{}).get('state') not in ('initialized','not_initialized')):
            raise InstallConflict('迁移或原初始化身份核对不完整。')
        _digest(review.get('history_digest'))
        current=managed_snapshot(self.backend,self.operation,self.release)
        if _resources(current)!=_resources(self.snapshot):raise InstallConflict('数据库核对期间原部署资源变化。')
        proof={'resources':_resources(current),'original_running':self.original_running,'catalog':catalog,
               'review':{key:value for key,value in review.items() if key!='epoch'}}
        digest=hashlib.sha256(json.dumps(proof,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
        return {'epoch':epoch,'snapshot_digest':digest,'summary':{
            'migrations_complete':review['migrations_complete'],'initialization':review['initialization']['state']}}

    def advance(self,prepared):
        self.service.execution=InspectionResources(self.store,self.operation,self.permit,receipt=prepared['receipt'])
        result=self._step('recover',prepared['target_epoch'],receipt=prepared).get('recovery',{})
        if (result.get('epoch')!=prepared['target_epoch'] or result.get('receipt')!=prepared['receipt']
                or type(result.get('replayed')) is not bool):raise InstallConflict('原数据库推进回执未核对。')
        return result


class ManagedRecovery:
    def __init__(self,coordinator,*,probe_factory=ManagedRecoveryProbe):
        self.coordinator,self.store,self.probe_factory=coordinator,coordinator.store,probe_factory
        self.reviews=RecoveryReviews(self.store);self.execution=RecoveryExecution(self.store)

    def _original(self,operation_id):
        operation=self.store.get(operation_id)
        if operation['status']!='needs_recovery' or operation['plan'].get('database_mode')!='managed':
            raise InstallConflict('原任务不在受管中断恢复状态。')
        release=self.coordinator.releases.get(operation['plan'].get('release_digest'))
        if release is None:raise InstallConflict('原受信发行物不可用，未换用其他版本。')
        release.revalidate()
        initialization=self.coordinator.private_initialization(operation)
        backend=self.coordinator.backend_factory(operation,initialization)
        if backend.supports_resume(release) is not True:raise InstallConflict('原发行物/适配器不支持已核对恢复。')
        return operation,release,backend

    def review(self,operation_id,*,actor_digest,session_digest):
        for value in (actor_digest,session_digest):_digest(value)
        with self.coordinator.exclusive_operation() as permit:
            operation,release,backend=self._original(operation_id)
            with self.probe_factory(self.coordinator,operation,release,backend,permit) as probe:
                observed=probe.observe(operation['epoch'])
                ticket=self.reviews.issue(operation_id,actor_digest=actor_digest,session_digest=session_digest,
                    snapshot_digest=observed['snapshot_digest'],database_epoch=observed['epoch'])
            return {**ticket,'summary':observed['summary']}

    def confirm(self,review_id,token,*,actor_digest,session_digest):
        with self.coordinator.exclusive_operation() as permit:
            bound=self.reviews.bound_review(review_id,token,actor_digest=actor_digest,session_digest=session_digest)
            if bound['finished']:
                accepted=self.reviews.accept(review_id,token,actor_digest=actor_digest,session_digest=session_digest,snapshot_digest=bound['snapshot_digest'])
                return {'operation_id':bound['operation_id'],'receipt':accepted['receipt'],'newly_queued':False,
                        'state':'queued' if accepted['recovery_queued'] else 'closed'}
            operation,release,backend=self._original(bound['operation_id'])
            prepared=None
            if bound['receipt']:
                with self.store._write() as db:
                    found=db.execute('SELECT receipt FROM recovery_execution WHERE receipt=?',[bound['receipt']]).fetchone()
                if found:prepared=self.execution.prepare(bound['receipt'],snapshot_digest=bound['snapshot_digest'],permit=permit)
            with self.probe_factory(self.coordinator,operation,release,backend,permit) as probe:
                observed=probe.observe(prepared['target_epoch'] if prepared else operation['epoch'],receipt=prepared['receipt'] if prepared else None)
                if (observed['snapshot_digest']!=bound['snapshot_digest'] or observed['epoch'] not in
                        ((bound['database_epoch'],bound['target_epoch']) if prepared else (bound['database_epoch'],))):
                    raise InstallConflict('确认前原部署或数据库已变化，请重新核对。')
                accepted=self.reviews.accept(review_id,token,actor_digest=actor_digest,session_digest=session_digest,snapshot_digest=observed['snapshot_digest'])
                prepared=self.execution.prepare(accepted['receipt'],snapshot_digest=observed['snapshot_digest'],permit=permit)
                result=probe.advance(prepared)
                after=probe.observe(prepared['target_epoch'],receipt=prepared['receipt'])
                if after['epoch']!=prepared['target_epoch'] or after['snapshot_digest']!=bound['snapshot_digest']:
                    raise InstallConflict('数据库推进后原结构或回执未核对，未重排原任务。')
            # Restore a probe-started PG before committing the queue. The same
            # coordinator permit prevents a worker from racing this restoration.
            return self.execution.commit_queue(prepared['receipt'],database_epoch=result['epoch'],snapshot_digest=after['snapshot_digest'],permit=permit)
