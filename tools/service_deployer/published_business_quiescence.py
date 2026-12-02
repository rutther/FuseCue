"""Bounded current-app pause for the existing published business restore.

The native restore deliberately requires no other database sessions. A durable
Root-authenticated intent makes a lost controller process recoverable without
adopting another container or inventing a business restoration receipt.
"""
import json
import time

from .backup_requests import _encoded
from .docker_service import DockerServiceError
from .local_application import LocalApplication
from .state import InstallConflict


class PublishedBusinessQuiescence:
    def __init__(self,execution,inspector):
        self.execution,self.inspector=execution,inspector
        self.queue=execution.requests.queue
        self.version=execution.check()
        with self.queue.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS published_business_quiescence
                (upgrade_id TEXT PRIMARY KEY, document TEXT NOT NULL, authentication TEXT NOT NULL)''')

    def _check_head(self):
        self.execution.permit.check(self.queue.store)
        head=self.queue.versions.head(self.version.deployment_id)
        if head is None or head['version']!=json.loads(self.version.document()):
            raise InstallConflict('业务收尾期间当前版本已变化，未启动其他应用。')

    def _record(self,value=None):
        self._check_head();q=self.queue;identity=self.execution.row['upgrade_id']
        with q.store._write() as db:
            if value is not None:
                document=_encoded(value).decode()
                db.execute('INSERT OR REPLACE INTO published_business_quiescence VALUES(?,?,?)',
                    [identity,document,q._mac(b'published-business-quiescence-v1\0',{'document':document})])
                return value
            raw=db.execute('SELECT document,authentication FROM published_business_quiescence WHERE upgrade_id=?',[identity]).fetchone()
            if raw is None:return None
            import hmac
            if not hmac.compare_digest(raw['authentication'],q._mac(
                    b'published-business-quiescence-v1\0',{'document':raw['document']})):
                raise InstallConflict('业务静默记录无法认证。')
            value=json.loads(raw['document'])
            if (set(value)!={'upgrade_id','writer_id','version','state'} or value['upgrade_id']!=identity
                    or value['version']!=json.loads(self.version.document()) or value['state'] not in ('intent','resumed')):
                raise InstallConflict('业务静默记录不属于当前原版本。')
            writer=self.execution.requests._row(db,value['writer_id'])
            if writer['upgrade_id']!=identity or writer['expected_head']!=self.execution.row['expected_head']:
                raise InstallConflict('业务静默记录不属于原收尾写入者。')
            return value

    def resume(self):
        """Also compensates a prior worker interruption, using its exact intent."""
        record=self._record()
        if record is None or record['state']=='resumed':return
        from .current_deployment import retained_deployment_components
        context=retained_deployment_components(self.inspector.resumes,self.inspector.catalog,
            self.version,permit=self.execution.permit)
        app=LocalApplication(context.service);row=app.inspect(context.environments['runtime'])
        if row is None or row['Id']!=self.version.container_id:
            raise InstallConflict('原静默应用不存在或CID已变化。')
        if row['State']['Status']=='exited':
            self.inspector.inspect_stopped(self.version,permit=self.execution.permit)
            self._check_head()
            context.service._run(['start',self.version.container_id],timeout=30)
        elif row['State']['Status']!='running':
            raise InstallConflict('原静默应用状态未知，未重新创建。')
        deadline=time.monotonic()+90
        while True:
            self._check_head()
            try:
                ready=context.service.health(container_id=self.version.container_id)=={
                    'status':'ready','instance_id':self.version.business_instance_id,'release_digest':self.version.release_digest}
            except (ValueError,OSError,DockerServiceError):ready=False
            if ready:break
            if time.monotonic()>=deadline:raise InstallConflict('原应用重启后尚未通过健康检查。')
            time.sleep(1)
        self.inspector.inspect(self.version,permit=self.execution.permit)
        self._record({**record,'state':'resumed'})

    def run(self,work):
        self.execution.check()
        proof=self.inspector.inspect(self.version,permit=self.execution.permit)
        q=self.queue;row=self.execution.row
        with q.store._write() as db:
            q.authority.require_intent(db,self.version,row['actor_hash'],row['session_hash'],
                action='restore_business',target_release=self.version.release_digest,original_id=row['upgrade_id'])
        self._record({'upgrade_id':row['upgrade_id'],'writer_id':row['id'],
            'version':json.loads(self.version.document()),'state':'intent'})
        try:
            LocalApplication(proof.components.service).stop_existing(proof.components.environments['runtime'],
                self.version.container_id,check_current=self.execution.check,before_stop=lambda identity:self._check_head())
            self.inspector.inspect_stopped(self.version,permit=self.execution.permit)
            return work()
        finally:
            # Restore the original process even when business recovery fails or
            # its grant expires; this does not reopen any channel or rewrite a receipt.
            self.resume()
