"""Web/worker boundary: atomically queue nonsecret plans and encrypted inputs."""
import hmac
from contextlib import contextmanager
import json
import re
import threading
from cryptography.fernet import Fernet, InvalidToken
from .state import _plan
from .executor import InstallExecutor
from .state import InstallConflict


class OperationPermit:
    """Lifetime/thread binding for one already OS-leased agent's critical section."""
    def __init__(self, coordinator):
        self.coordinator, self.thread, self.active = coordinator, threading.get_ident(), True

    def check(self, store):
        if (not self.active or self.thread != threading.get_ident()
                or self.coordinator.store.path != store.path or not self.coordinator._execution_lock.locked()):
            raise InstallConflict('恢复操作不在原部署代理的有效互斥区内。')


class InstallCoordinator:
    def __init__(self, store, storage, releases, key, backend_factory, *, capacity=None,capacity_budgets=None):
        self.store, self.storage, self.releases = store, storage, dict(releases)
        self.cipher, self.key = Fernet(key), key
        self.backend_factory = backend_factory
        self.backends = {}
        self.capacity,self.capacity_budgets=capacity,capacity_budgets or {}
        # One coordinator per OS-leased deployment agent. Read-only RPCs use
        # the store directly and stay responsive while its worker is executing.
        self._execution_lock = threading.Lock()

    @contextmanager
    def exclusive_operation(self):
        if not self._execution_lock.acquire(blocking=False):
            raise InstallConflict('原安装或恢复步骤仍在执行，请等待其结果后再核对。')
        permit = OperationPermit(self)
        try:
            yield permit
        finally:
            permit.active = False
            self._execution_lock.release()

    def queue(self, request_key, plan, initialization):
        if self.capacity is not None:
            from .capacity import bind_budget
            if self.capacity.summary().get('reconciliation_required'):
                raise ValueError('主机启动或容量策略已变化，请先核对原预留；未创建新安装任务。')
            bind_budget(plan,self.capacity_budgets.get(plan.get('database_connection')))
        if plan.get('release_digest') not in self.releases or plan.get('instance_id') != self.storage.target_instance:
            raise ValueError('发行版本或安装实例无效。')
        if (not isinstance(initialization, dict) or set(initialization) != {'username', 'password', 'workspace_name', 'workspace_slug'}
                or any(not isinstance(value, str) for value in initialization.values())
                or not re.fullmatch('[A-Za-z0-9_@.+-]{1,150}', initialization['username'])
                or not 12 <= len(initialization['password']) <= 1000
                or not 1 <= len(initialization['workspace_name'].strip()) <= 120
                or not re.fullmatch('[a-z0-9_-]{1,120}', initialization['workspace_slug'])):
            raise ValueError('管理员或工作区初始化信息无效。')
        identities = {}
        for target in set(plan.get('storage', {}).values()):
            snapshot = self.storage.discover(target)
            identities[target] = {'device': snapshot.device, 'inode': snapshot.inode, 'mount_id': snapshot.mount_id}
        if 'storage_identity' in plan and plan['storage_identity'] != identities:
            raise ValueError('已核对的存储挂载已改变，请重新选择并核对目标。')
        plan = {**plan, 'storage_identity': identities}
        document = json.dumps({'request_key': request_key, 'plan': _plan(plan), 'initialization': initialization},
                              sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()
        sealed = self.cipher.encrypt(document)
        fingerprint = hmac.digest(self.key, document, 'sha256').hex()
        return self.store.create(request_key, plan, sealed_parameters=sealed, private_fingerprint=fingerprint)

    def run_next(self):
        with self._execution_lock:
            return self._run_next()

    def _run_next(self):
        operation = self.store.next_queued()
        if operation is None:
            return None
        release = self.releases.get(operation['plan'].get('release_digest'))
        if release is None:
            raise ValueError('队列中的发行版本不可用。')
        initialization = self.private_initialization(operation)
        backend = self.backend_factory(operation, initialization)
        budget=None
        if self.capacity is not None:
            from .capacity import bind_budget
            budget=bind_budget(operation['plan'],self.capacity_budgets.get(operation['plan'].get('database_connection')))
        result = InstallExecutor(self.store, self.storage,capacity=self.capacity,capacity_budget=budget).run(operation['id'], release, backend)
        # Owned lifetime remains explicit until the deployment supervisor takes
        # ownership. Do not let web-request completion terminate the service.
        self.backends[operation['id']] = backend
        return result

    def private_initialization(self, operation):
        """Reuse the authenticated original document, never fresh UI input.

        Only the deployment worker/recovery coordinator may call this. It is
        deliberately absent from all RPC/catalog/public response contracts.
        """
        try:
            record = self.store.private_parameter_record(operation['id'])
            document = self.cipher.decrypt(record['sealed'])
            fingerprint = hmac.digest(self.key, document, 'sha256').hex()
            if not hmac.compare_digest(fingerprint, record['fingerprint']):
                raise ValueError('Invalid original fingerprint')
            private = json.loads(document)
            if (not isinstance(private, dict) or set(private) != {'request_key', 'plan', 'initialization'}
                    or private['request_key'] != record['request_key'] or private['plan'] != _plan(operation['plan'])
                    or not isinstance(private['initialization'], dict)
                    or set(private['initialization']) != {'username', 'password', 'workspace_name', 'workspace_slug'}
                    or any(not isinstance(value, str) for value in private['initialization'].values())):
                raise ValueError('安装配置关联不一致。')
        except (InvalidToken, ValueError, KeyError, TypeError):
            raise ValueError('无法验证或解密安装配置。') from None
        return private['initialization']
