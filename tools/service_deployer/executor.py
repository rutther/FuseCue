"""Shared synchronous worker engine; the web request only queues operations."""
from .state import InstallConflict
from .capacity import CapacityError


class ExecutionError(RuntimeError):
    pass


class InstallExecutor:
    def __init__(self, store, storage, *, capacity=None, capacity_budget=None):
        self.store, self.storage = store, storage
        if (capacity is None)!=(capacity_budget is None):
            raise ValueError('容量预留需要共享账本和明确的阶段预算。')
        self.capacity,self.capacity_budget=capacity,capacity_budget

    def run(self, operation_id, release, backend):
        resume=self.store.resume_ticket(operation_id)
        support=getattr(type(backend),'supports_resume',None)
        if resume and (not callable(getattr(type(backend),'resume_provision',None))
                       or callable(support) and backend.supports_resume(release) is not True):
            raise ExecutionError('当前适配器不具备已核对的恢复执行能力；未按全新安装重跑。')
        token, epoch = self.store.claim(operation_id)
        grant=None;backend_started=False
        try:
            # Management steps must receive the durable claimed generation,
            # never the pre-claim epoch used by the queue/confirmation view.
            operation = self.store.get(operation_id)
            resume=self.store.resume_ticket(operation_id)
            if callable(getattr(type(backend),'bind_execution',None)):
                from .execution_resources import ExecutionResources
                backend.bind_execution(ExecutionResources(self.store,operation_id,token,epoch))
            plan = operation['plan']
            if plan.get('release_digest') != release.digest or plan['instance_id'] != self.storage.target_instance:
                raise ExecutionError('安装目标或发行物不匹配。')
            self.store.advance(operation_id, token, epoch, 'preflight')
            release.revalidate()
            targets = set(plan.get('storage', {}).values())
            if not targets:
                raise ExecutionError('没有选择存储目标。')
            for target in targets:
                snapshot = self.storage.discover(target)
                expected = plan.get('storage_identity', {}).get(target)
                if expected is not None and expected != {'device': snapshot.device, 'inode': snapshot.inode, 'mount_id': snapshot.mount_id}:
                    raise ExecutionError('排队后存储目标已变化，请核对恢复。')
                self.storage.preflight(snapshot, required_bytes=release.required_bytes)
            if self.capacity is not None:
                grant=self.capacity.reserve(self.storage,operation_id,epoch,token,self.capacity_budget)
            provision=(lambda op,rel:backend.resume_provision(op,rel,resume)) if resume else backend.provision
            for phase, action in [('provision', provision), ('migrate', backend.migrate),
                                  ('initialize', backend.initialize)]:
                self.store.advance(operation_id, token, epoch, phase)
                if grant is not None:self.capacity.check(grant,self.storage)
                backend_started=True
                action(operation, release)
                if not self.store.execution_current(operation_id,token,epoch):
                    raise InstallConflict('旧执行身份不能继续安装或释放容量。')
                if grant is not None:self.capacity.finish_phase(grant,self.storage,phase)
            self.store.advance(operation_id, token, epoch, 'health')
            release.revalidate()
            if grant is not None:self.capacity.check(grant,self.storage)
            backend.start(operation, release)
            health = backend.health(operation, release)
            if grant is not None:
                if (not self.store.execution_current(operation_id,token,epoch)
                        or health!={'status':'ready','instance_id':plan['instance_id'],'release_digest':release.digest}):
                    raise InstallConflict('未核对原运行健康及执行身份，不能释放容量。')
                self.capacity.finish_phase(grant,self.storage,'health')
            self.store.complete(operation_id, token, epoch, health)
            if grant is not None:self.capacity.release(grant)
            return self.store.get(operation_id)
        except Exception as error:
            # A late failed worker has no authority to stop its successor's
            # containers or overwrite the recovery state after revocation.
            if self.store.execution_current(operation_id,token,epoch):
                try:
                    cleanup=getattr(type(backend),'cleanup_failed_resume',None)
                    if backend_started:
                        if resume and callable(cleanup):backend.cleanup_failed_resume()
                        else:backend.stop()
                finally:
                    self.store.require_recovery(operation_id, token, epoch,
                        'capacity_check_failed' if isinstance(error,CapacityError) else 'installation_failed')
            raise ExecutionError('安装未完成，已保留状态供核对恢复。') from None
