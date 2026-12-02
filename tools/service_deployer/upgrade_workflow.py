"""Private bounded upgrade recovery scheduling over existing durable records.

One grant per advance, one root permit, no generic retry, web callback or shell.
Publishing compatible code is distinct from completion of capacity cleanup.
"""
from .state import InstallConflict


class UpgradeWorkflow:
    def __init__(self, application_driver):
        from .upgrade_compensation_application import CompensationApplicationDriver
        from .upgrade_compensation_publication import CompensationPublisher
        if not isinstance(application_driver, CompensationApplicationDriver):
            raise ValueError('升级协调需要可信的补偿应用执行器。')
        self.application=application_driver
        self.native=application_driver.native
        self.queue=application_driver.inspector.queue
        self.operations=self.queue.compensations
        self.publisher=CompensationPublisher(application_driver)

    @classmethod
    def from_deployment(cls, queue, resumes, producer):
        from .upgrade_compensation_scene import CompensationSceneInspector
        from .upgrade_compensation import CompensationDriver
        from .upgrade_compensation_native import CompensationNativeDriver
        from .upgrade_compensation_application import CompensationApplicationDriver
        inspector=CompensationSceneInspector(queue,resumes,producer)
        return cls(CompensationApplicationDriver(CompensationNativeDriver(CompensationDriver(inspector))))

    def _reject_unclaimed(self, expected):
        """Close only this authentic unclaimed grant; do not touch Root work."""
        with self.operations.store._write() as db:
            row=self.operations._grant(db,expected['id'])
            if row['status']=='expired' and row['authentication']==expected['authentication']:
                return self.operations._grant_public(row)
            if row!=expected or row['status']!='queued':
                raise InstallConflict('原待执行补偿授权已变化，未拒绝其他工作。')
            db.execute("UPDATE upgrade_compensation_grant SET status='rejected' WHERE id=?",[row['id']])
            row=self.operations._grant(db,row['id'])
        return {**self.operations._grant_public(row),'error_code':'admission_rejected'}

    def _published(self, execution):
        with self.operations.store._write() as db:
            row=self.operations._grant(db,execution.row['id'])
            if row['status']!='succeeded':return None
            proof=self.publisher.records.record(db,row['operation_id'])
            if proof['grant_id']!=row['id']:
                raise InstallConflict('已提交发布不属于本次执行授权。')
        binding=row['input']
        try:
            result=self.publisher.get(row['operation_id'],actor_digest=binding['actor_hash'],session_digest=binding['session_hash'])
        except PermissionError:
            # The worker can attest the already committed grant, but must not
            # bypass revoked business authority to return publication details.
            return {**self.operations._grant_public(row),'error_code':'published_read_authorization_required'}
        return {**self.operations._grant_public(row),'result':result}

    def run_next(self):
        o=self.operations
        o.expire_queued()
        with self.queue.coordinator.exclusive_operation() as permit:
            with o.store._write() as db:
                raw=db.execute("SELECT id FROM upgrade_compensation_grant WHERE status='queued' ORDER BY rowid LIMIT 1").fetchone()
                if raw is None:return None
                row=o._grant(db,raw['id'])
            try:
                execution=o.claim(row['id'],permit=permit)
            except (ValueError,PermissionError):
                return self._reject_unclaimed(row)
            try:
                # Existing application work implies a reverse stage already
                # reached its own checkpoint. Its driver rechecks that proof;
                # replaying native.apply here would misclassify the scene.
                if execution.step('application') is None:
                    self.native.apply(execution)
                self.application.start(execution)
                self.publisher.publish(execution)
                return self._published(execution)
            except Exception:
                # A reply may be lost after the atomic head/grant publication.
                # Such work must never be interrupted or run a second time.
                published=self._published(execution)
                if published is not None:return published
                result=execution.interrupt()
                return {**result,'error_code':'compensation_interrupted'}
