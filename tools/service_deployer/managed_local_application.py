"""Worker-only restored Web startup on the existing signed follow-up queue."""
import hashlib
import hmac
import json
import re
import time

from .backup_requests import _encoded
from .state import InstallConflict


def _mac(queue,body):
    return hmac.digest(queue.restores.coordinator.key,b'restore-local-application-v1\0'+_encoded(body),'sha256').hex()


def _job(queue,row):
    document=row.get('job_doc')
    if not isinstance(document,str) or not hmac.compare_digest(row.get('job_hash') or '',
            _mac(queue,{'input_hash':row['input_hash'],'job_doc':document})):
        raise InstallConflict('本地应用缺少认证资源意图，原现场已保留。')
    return json.loads(document)


def _result(queue,row,value):
    job=_job(queue,row)
    if (not isinstance(value,dict) or set(value)!={'container_id','loopback_port','health'}
            or value['container_id']!=row.get('container_id') or not isinstance(value['container_id'],str)
            or not re.fullmatch('[a-f0-9]{64}',value['container_id'])
            or type(value['loopback_port']) is not int or value['loopback_port']!=job['loopback_port']
            or value['health']!={'status':'ready','instance_id':job['business_instance_id'],'release_digest':job['release_digest']}):
        raise InstallConflict('本地应用健康结果未绑定原容器、业务身份和批准端口。')
    return value


def application_result(queue,row):
    if row.get('job_doc') is not None:_job(queue,row)
    document=row.get('result_doc')
    if document is None:
        if row['status']=='succeeded':raise InstallConflict('本地应用缺少完成凭据。')
        return None
    if not hmac.compare_digest(row.get('result_hash') or '',_mac(queue,{'input_hash':row['input_hash'],'result_doc':document})):
        raise InstallConflict('本地应用完成凭据无法验证。')
    return _result(queue,row,json.loads(document))


class ApplicationExecution:
    """Current queue lease + original restore/activation, atomically fenced."""
    def __init__(self,queue,row,token,permit):
        self.queue,self.row,self.token,self.permit,self.claimed=queue,row,token,permit,False
        self.origin=queue.restores._record(row['restore_id'])
        latest=queue.activations.latest(row['restore_id'],self.origin['installation_id'],
            actor_digest=row['actor_hash'],session_digest=row['session_hash'])
        if latest is None or latest['status']!='succeeded':raise InstallConflict('原本地启用尚未完成。')
        with queue.store._write() as db:
            activation=queue.activations._authenticated(db.execute('SELECT * FROM restore_activation_request WHERE id=?',[latest['id']]).fetchone())
        self.activation={key:activation[key] for key in ('id','input_hash','result_hash','status','epoch')}
        self.native_epoch=activation['native_epoch']

    def _root(self,db):
        self.permit.check(self.queue.store)
        self.queue._current(self.row,self.token,db=db)
        origin=self.queue.restores._authenticated(db.execute('SELECT * FROM restore_request WHERE id=?',[self.row['restore_id']]).fetchone())
        activation=self.queue.activations._authenticated(db.execute('SELECT * FROM restore_activation_request WHERE id=?',[self.activation['id']]).fetchone())
        state=db.execute('SELECT * FROM maintenance_operation WHERE id=?',[self.row['restore_id']]).fetchone()
        expected=('running','start_local_app',self.row['expected_epoch']+1) if self.claimed else (
            'awaiting_cutover','local_enabled',self.row['expected_epoch'])
        if (origin['input_hash']!=self.origin['input_hash'] or origin['result_hash']!=self.origin['result_hash']
                or any(activation[key]!=value for key,value in self.activation.items())
                or state is None or state['kind']!='restore' or (state['state'],state['phase'],state['epoch'])!=expected
                or (self.claimed and not hmac.compare_digest(state['token_hash'] or '',hashlib.sha256(self.token.encode()).hexdigest()))):
            raise InstallConflict('原恢复、启用凭据或本地应用执行代次已变化。')

    def check(self):
        with self.queue.store._write() as db:self._root(db)

    def claim(self):
        if self.claimed:raise InstallConflict('原本地应用已开始，不重复接管。')
        with self.queue.store._write() as db:
            self._root(db)
            if self.row['expires_at']<=time.time():raise InstallConflict('本地应用启动确认已过期。')
            db.execute("""UPDATE maintenance_operation SET state='running',phase='start_local_app',epoch=epoch+1,
                token_hash=?,updated_at=? WHERE id=?""",[hashlib.sha256(self.token.encode()).hexdigest(),time.time(),self.row['restore_id']])
        self.claimed=True

    def intent(self,service,environment):
        if not self.claimed:raise InstallConflict('本地应用尚未授权执行。')
        target=json.loads(self.origin['target_doc']);source=json.loads(self.origin['source_doc'])
        profile=self.queue.restores.adapter.profiles[target['database_connection']]
        from .network_policy import validate_policy
        policy=validate_policy(target['network_policy'])
        if (service.name!='siteos-cv-app-'+hashlib.sha256(target['deployment_id'].encode()).hexdigest()[:24]
                or service.instance_id!=source['business_instance_id'] or service.image!=profile['service_image']
                or service.loopback_port!=policy['port'] or not isinstance(service.network_id,str)
                or not re.fullmatch('[a-f0-9]{64}',service.network_id)):
            raise InstallConflict('本地应用必须使用原槽位镜像、网络和批准入口。')
        job={'name':service.name,'image':service.image,'network_id':service.network_id,
            'loopback_port':policy['port'],'business_instance_id':source['business_instance_id'],
            'release_digest':source['release_digest'],'restore_hash':self.origin['input_hash'],
            'restore_result_hash':self.origin['result_hash'],'activation':self.activation,
            'environment_hash':_mac(self.queue,{'environment':environment}),'execution_epoch':self.row['epoch']}
        document=_encoded(job).decode()
        with self.queue.store._write() as db:
            self._root(db)
            current=db.execute('SELECT job_doc FROM restore_resume_request WHERE id=?',[self.row['id']]).fetchone()
            if current['job_doc'] is not None:raise InstallConflict('原本地应用意图不能覆盖或替换。')
            db.execute('UPDATE restore_resume_request SET job_doc=?,job_hash=? WHERE id=?',
                [document,_mac(self.queue,{'input_hash':self.row['input_hash'],'job_doc':document}),self.row['id']])

    def observe(self,identity):
        if not isinstance(identity,str) or not re.fullmatch('[a-f0-9]{64}',identity):raise ValueError('本地应用实际容器ID无效。')
        with self.queue.store._write() as db:
            self._root(db)
            row=dict(db.execute('SELECT * FROM restore_resume_request WHERE id=?',[self.row['id']]).fetchone())
            _job(self.queue,row)
            if row['container_id'] not in (None,identity):raise InstallConflict('原本地应用CID不可替换。')
            db.execute('UPDATE restore_resume_request SET container_id=? WHERE id=?',[identity,self.row['id']])

    def finish(self,result):
        with self.queue.store._write() as db:
            self._root(db)
            current=dict(db.execute('SELECT * FROM restore_resume_request WHERE id=?',[self.row['id']]).fetchone())
            document=_encoded(_result(self.queue,current,result)).decode() if result is not None else None
            if result is not None and not self.claimed:raise InstallConflict('未执行的本地应用不能标记就绪。')
            if self.claimed:
                db.execute("UPDATE maintenance_operation SET state=?,phase=?,token_hash=NULL,updated_at=? WHERE id=?",
                    ['awaiting_cutover' if result is not None else 'needs_recovery',
                     'local_ready' if result is not None else 'application_inspect_required',time.time(),self.row['restore_id']])
            db.execute('UPDATE restore_resume_request SET status=?,error_code=?,token_hash=NULL,updated_at=?,result_doc=?,result_hash=? WHERE id=?',
                ['succeeded' if result is not None else 'needs_recovery' if self.claimed else 'failed',
                 '' if result is not None else 'inspection_required',time.time(),document,
                 _mac(self.queue,{'input_hash':self.row['input_hash'],'result_doc':document}) if document else None,self.row['id']])


def run_application(queue,row,token):
    with queue.restores.coordinator.exclusive_operation() as permit:
        execution=ApplicationExecution(queue,row,token,permit)
        try:
            result=queue.applications.start(row,permit=permit,execution=execution)
            execution.finish(result)
        except Exception:
            execution.finish(None)
    return queue.get(row['id'],actor_digest=row['actor_hash'],session_digest=row['session_hash'])


class ManagedLocalApplication:
    def __init__(self,restore):self.restore=restore

    def start(self,row,*,permit,execution):
        from .restore_continuation import review_local_application_slot
        from .local_application import LocalApplication
        adapter=self.restore;adapter._require_root();execution.check()
        # Both proofs retain the original restore/native receipt and exact resources.
        proof=review_local_application_slot(adapter,row['restore_id'],permit=permit,
            activation_epoch=execution.native_epoch)
        proof.slot.check();execution.claim()
        proof=review_local_application_slot(adapter,row['restore_id'],permit=permit,
            activation_epoch=proof.receipt['epoch']-1,running=True)
        service=proof.job.service
        execution.intent(service,proof.slot.environment)
        def current():execution.check()
        def created(identity):
            execution.observe(identity);proof.slot.check()
        result=LocalApplication(service).start_new(proof.slot.environment,check_current=current,on_created=created)
        proof.slot.check_application(result['container_id'])
        execution.check()
        return result
