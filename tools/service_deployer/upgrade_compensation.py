"""Private explicit compensation stages; public execution stays disabled.

The stop stage consumes the actual original scene and preserves all original
upgrade/backup/native rows. A lost stop reply is observed under fresh authority,
never replayed. Native reversal/publication are not implemented by this stage.
"""
import hashlib,json

from .capacity import CapacityError
from .local_application import LocalApplication
from .managed_application_upgrade import ManagedApplicationUpgrade
from .secrets_store import DeploymentSecrets
from .state import InstallConflict
from .upgrade_compensation_scene import CompensationSceneInspector
from .upgrade_compensation_state import CompensationExecution
from .upgrade_continuation import _ledger,_lineage


class CompensationDriver:
    def __init__(self,inspector):
        if not isinstance(inspector,CompensationSceneInspector):
            raise ValueError('补偿执行必须使用真实原场景核对器。')
        self.inspector=inspector;self.queue=inspector.queue

    def _peak(self,execution,scene,*,check_space=True):
        """Check, but do not adopt/release, the retained original full peak."""
        if type(check_space) is not bool:raise ValueError('峰值核对模式必须明确。')
        execution.check();q=self.queue;identity=scene.evidence.row['id']
        actual=_ledger(q,identity)
        with q.store._write() as db:
            execution._current(db)
            parent=q._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[identity]).fetchone())
            base=q._capacity_document(parent)
            if base is None:raise CapacityError('原升级完整峰值合同缺失。')
            has_handoff=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='application_upgrade_capacity_handoff'").fetchone()
            if has_handoff:_lineage(q,db,parent,actual)
            elif (actual['epoch'],actual['token_hash'])!=(base['operation_epoch'],base['capacity_hash']):
                raise CapacityError('原峰值没有可认证的执行来源。')
            if (actual['state']!='active' or actual['cursor']!=0
                    or actual['instance_id']!=parent['deployment_id']
                    or json.loads(actual['plan'])!=base['plan']
                    or hashlib.sha256(actual['plan'].encode()).hexdigest()!=actual['fingerprint']
                    or q.coordinator.capacity._plan(scene.registry,base['budget'])!=base['plan']):
                raise CapacityError('原升级完整峰值已变化或提前释放。')
        ledger=q.coordinator.capacity
        with ledger._write() as db:
            ledger._metadata(db)
            current=db.execute('SELECT * FROM capacity_claim WHERE operation_id=?',[identity]).fetchone()
            if current is None or dict(current)!=actual:raise CapacityError('补偿核对期间原峰值执行者已变化。')
            if check_space:ledger._space(db,current,scene.registry)
            else:ledger._samples(json.loads(current['plan']),scene.registry)
        execution.check()

    def stop_original_target(self,execution):
        if not isinstance(execution,CompensationExecution) or execution.operations.queue is not self.queue:
            raise ValueError('补偿执行授权不属于此原任务队列。')
        execution.check()
        reverse=execution.step('database')
        if execution.step('application') is not None or reverse is not None and reverse['container_id'] is not None:
            raise InstallConflict('补偿已进入后续阶段，必须核对原补偿结果，不能重走原停止阶段。')
        scene=self.inspector.inspect(execution);self._peak(execution,scene)
        if reverse is not None:
            from .upgrade_compensation_native import native_parts
            parts=native_parts(execution,scene.components,self.inspector.producer,scene.registry)
            if reverse['contract']!=parts.contract:raise InstallConflict('停止前反向任务意图不是同一批准合同。')
            parts.capacity()
            if parts.job._inspect(parts.job.name) is not None:raise InstallConflict('反向任务已有未知创建结果，不能重走停止。')
        observed=scene.observation;old=execution.step('stop_target')
        if observed.target_id is None:
            if old is not None:raise InstallConflict('原任务没有目标应用，补偿停止记录却存在。')
            return scene
        e=scene.evidence
        release,runtime=self.queue.catalog.target(e.approval)
        target=ManagedApplicationUpgrade._service(scene.components.service,release,runtime,generation=e.row['id'])
        saved=DeploymentSecrets(self.queue.store,self.queue.coordinator.key).get('application-upgrade-env:'+e.row['id'])
        if saved is None:raise InstallConflict('原目标私有环境缺失。')
        contract={'container_id':observed.target_id,'name':target.name,'image_id':target.image,
            'original_id':e.row['id'],'environment_hash':self.queue._mac(
                b'application-upgrade-environment-v1\0',{'environment':saved['runtime']})}
        if old is not None:
            if old['contract']!=contract or old['container_id'] not in (None,observed.target_id):
                raise InstallConflict('原补偿停止意图或CID不一致。')
            if old['result'] is not None:
                if old['result']!={'container_id':observed.target_id,'quiescent':True,'state':observed.target_state}:
                    raise InstallConflict('原目标在停止完成后发生变化，不能再次停止。')
                return scene
            if old['container_id'] is not None and observed.target_state=='running':
                raise InstallConflict('原停止结果未知且目标仍在运行，必须先核对，不重复发送停止。')
        def record(identity):
            if identity!=observed.target_id:raise InstallConflict('停止回调不是已核验的原目标。')
            execution.check();fresh=self.inspector.inspect(execution);self._peak(execution,fresh)
            if (fresh.observation.target_id,fresh.observation.target_state)!=(observed.target_id,observed.target_state):
                raise InstallConflict('原目标CID或状态在停止前变化。')
            execution.intent('stop_target',contract);execution.observe('stop_target',identity)
        if observed.target_state=='running':
            LocalApplication(target).stop_existing(saved['runtime'],observed.target_id,
                check_current=execution.check,before_stop=record)
        else:record(observed.target_id)
        final=self.inspector.inspect(execution);self._peak(execution,final)
        if final.observation.target_id!=observed.target_id or final.observation.target_state not in ('created','exited'):
            raise InstallConflict('原目标尚未证明静止，保留原停止意图供新授权核对。')
        execution.result('stop_target',{'container_id':observed.target_id,'quiescent':True,'state':final.observation.target_state})
        return final
