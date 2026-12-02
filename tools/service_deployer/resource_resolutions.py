"""Audited quiescing of exact owned installation jobs, never SQL authorization.

Original execution observations remain immutable. Resolution attempts are
separate: a prepared record precedes any stop; a lost reply remains unknown
until the same container identity is inspected again. No fuzzy PID kills,
container removal, directory deletion, provisioning or shared-PG shutdown.
"""
import hashlib
import json
import time

from .coordinator import OperationPermit
from .docker_service import DockerServiceError
from .environment_snapshot import load_environment
from .install_contract import uses_install_fence
from .recovery_resources import management_jobs, _environment
from .recovery_reviews import RecoveryReviews
from .state import InstallConflict


def _contract_hash(row):
    return hashlib.sha256(json.dumps(row['contract'], sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


class ResourceResolutions:
    def __init__(self, store):
        self.store = store
        with store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS resource_resolution (
                id INTEGER PRIMARY KEY, operation_id TEXT NOT NULL, resource_epoch INTEGER NOT NULL,
                resource_key TEXT NOT NULL, contract_hash TEXT NOT NULL, review_id TEXT NOT NULL,
                root_epoch INTEGER NOT NULL, state TEXT NOT NULL CHECK(state IN ('prepared','absent','stopped')),
                container_id TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL)''')
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_pending_resolution ON resource_resolution(operation_id,resource_epoch,resource_key) WHERE state='prepared'")

    def _check(self, operation, receipt, permit):
        if not isinstance(permit, OperationPermit):
            raise InstallConflict('恢复操作缺少有效的部署互斥区。')
        permit.check(self.store)
        confirmation = RecoveryReviews(self.store).confirmed(receipt)
        if (confirmation['operation_id'] != operation['id'] or confirmation['epoch'] != operation['epoch']
                or self.store.get(operation['id']) != operation):
            raise InstallConflict('资源处置不属于原任务或已确认的代次。')
        return confirmation

    def _prepare(self, operation, row, identity, confirmation):
        digest = _contract_hash(row)
        with self.store._write() as db:
            previous = db.execute('''SELECT * FROM resource_resolution WHERE operation_id=? AND resource_epoch=?
                AND resource_key=? ORDER BY id DESC LIMIT 1''', [operation['id'], row['epoch'], row['key']]).fetchone()
            if previous and previous['contract_hash'] != digest:
                raise InstallConflict('原资源合同已变化，未覆盖处置记录。')
            if previous and previous['state'] == 'prepared' and previous['container_id'] != identity:
                raise InstallConflict('尚未查回的原容器身份与当前资源不同。')
            if previous and previous['container_id'] == identity and previous['state'] in ('prepared','absent','stopped'):
                return previous['id']
            now = time.time()
            return db.execute('''INSERT INTO resource_resolution(operation_id,resource_epoch,resource_key,contract_hash,
                review_id,root_epoch,state,container_id,created_at,updated_at) VALUES(?,?,?,?,?,?,'prepared',?,?,?)''',
                [operation['id'], row['epoch'], row['key'], digest, confirmation['id'], operation['epoch'], identity, now, now]).lastrowid

    def _finish(self, identity, state):
        with self.store._write() as db:
            row = db.execute('SELECT * FROM resource_resolution WHERE id=?', [identity]).fetchone()
            if row is None or row['state'] not in ('prepared', state):
                raise InstallConflict('资源处置结果已变化，未覆盖原记录。')
            db.execute('UPDATE resource_resolution SET state=?,updated_at=? WHERE id=?', [state, time.time(), identity])

    def quiesce(self, service, operation, receipt, *, permit, vault):
        try:
            return self._quiesce(service, operation, receipt, permit=permit, vault=vault)
        except DockerServiceError:
            raise InstallConflict('遗留任务身份、隔离或停止核对未通过；未允许SQL恢复。') from None

    def _quiesce(self, service, operation, receipt, *, permit, vault):
        confirmation = self._check(operation, receipt, permit)
        if (vault.store.path != self.store.path or service.instance_id != operation['plan']['instance_id']
                or service.deployment_id != operation['plan']['instance_id']
                or service.release.digest != operation['plan']['release_digest'] or not uses_install_fence(service.release)):
            raise InstallConflict('资源处置目标或签名执行能力不匹配。')
        jobs = management_jobs(service)
        rows = self.store.resources(operation['id'])
        latest = {row['key']: row for row in rows}
        candidates = {key: row for key, row in latest.items()
                      if row['kind'] == 'container' and row['contract'].get('role') == 'management'}
        by_name = {job['name']: job for job in jobs}
        if set(by_name) - set(candidates):
            raise InstallConflict('仍有未登记的管理任务，不能按名称猜测归属。')
        # Validate ALL candidates before the first side effect.
        for key, row in candidates.items():
            contract = row['contract']
            if (row['epoch'] > operation['epoch'] or contract.get('instance_id') != service.instance_id
                    or contract.get('release_digest') != service.release.digest or contract.get('name') != key
                    or contract.get('owner_id') != service.labels['siteos.conversations.owner']
                    or contract.get('image') != service.image):
                raise InstallConflict('管理任务台账不属于原实例、发行物或镜像。')
            job = by_name.get(key)
            if job:
                if (contract.get('command') != job['command']
                        or row['observed'] not in (None, {'id': job['id']})):
                    raise InstallConflict('当前管理任务与原创建意图不一致。')
                actual = service._inspect(job['id'])
                if actual is None:
                    raise InstallConflict('管理任务在核对期间消失，请查回原结果。')
                service._owned(actual, key)
                phase = 'common' if job['command'] == ['provision_database'] else 'migration'
                _environment(actual, load_environment(vault, operation['id'], phase))
        results = []
        for key, row in candidates.items():
            self._check(operation, receipt, permit)
            job = by_name.get(key)
            if not job:
                if service._inspect(key) is not None:
                    raise InstallConflict('缺失资源在核对期间重新出现，未记为不存在。')
                resolution = self._prepare(operation, row, None, confirmation)
                if service._inspect(key) is not None:
                    raise InstallConflict('原资源出现，处置保持未知，请重新核对。')
                self._check(operation, receipt, permit)
                self._finish(resolution, 'absent')
                results.append({'key': key, 'state': 'absent'})
                continue
            resolution = self._prepare(operation, row, job['id'], confirmation)
            current = service._inspect(job['id'])
            if current is None or current.get('Id') != job['id']:
                raise InstallConflict('原任务ID在停止前发生变化，结果保持未知。')
            service._owned(current, key)
            phase = 'common' if job['command'] == ['provision_database'] else 'migration'
            _environment(current, load_environment(vault, operation['id'], phase))
            self._check(operation, receipt, permit)
            if current.get('State', {}).get('Status') not in ('exited', 'dead'):
                service._run(['stop', '--time', '15', job['id']], timeout=25)
            remaining = {value['name']: value for value in management_jobs(service)}.get(key)
            if remaining is None or remaining['id'] != job['id'] or remaining['active']:
                raise InstallConflict('原管理任务尚未确认停止，未允许SQL恢复。')
            self._check(operation, receipt, permit)
            self._finish(resolution, 'stopped')
            results.append({'key': key, 'state': 'stopped', 'id': job['id']})
        return results


def resolved_observations(store, operation, latest):
    """Read audit facts only. A later resource must still match its exact ID."""
    with store._write() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='resource_resolution'").fetchone():
            return {}
        records = db.execute('''SELECT r.*,q.plan_hash,q.private_hash,q.sealed_hash,q.epoch AS review_epoch,q.state AS review_state,
            q.operation_id AS review_operation,q.confirmed_at
            FROM resource_resolution r JOIN recovery_review q ON q.id=r.review_id
            WHERE r.operation_id=? ORDER BY r.id''', [operation['id']]).fetchall()
        original = db.execute('''SELECT o.fingerprint,p.fingerprint AS private_hash,p.sealed
            FROM operation o JOIN private_parameter p ON p.operation_id=o.id WHERE o.id=?''', [operation['id']]).fetchone()
        result = {}
        for record in records:
            key = record['resource_key']; row = latest.get(key)
            if (original is None or row is None or row['kind'] != 'container' or row['contract'].get('role') != 'management'
                    or row['epoch'] != record['resource_epoch'] or _contract_hash(row) != record['contract_hash']
                    or record['review_operation'] != operation['id'] or record['confirmed_at'] is None
                    or record['review_epoch'] != record['root_epoch'] or record['root_epoch'] > operation['epoch']
                    or record['review_state'] != 'confirmed' or record['plan_hash'] != original['fingerprint']
                    or record['private_hash'] != original['private_hash']
                    or record['sealed_hash'] != hashlib.sha256(bytes(original['sealed'])).hexdigest()):
                raise InstallConflict('资源处置审计与原任务或合同不匹配。')
            if record['state'] == 'prepared':
                result.pop(key, None)
            elif record['state'] == 'absent':
                result[key] = None
            elif record['state'] == 'stopped':
                result[key] = {'id': record['container_id']}
        return result
