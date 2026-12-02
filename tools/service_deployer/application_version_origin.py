"""Worker-only enrollment of a proven original restored application.

The caller observes the exact runtime, approved environment and readonly owned
native PG head while holding the same OS-leased operation permit. These input
facts are not accepted by a public RPC, Web form or an ordinary status GET.
Enrollment preserves all original install/restore/activation/start receipts.
"""
from dataclasses import dataclass,field
import hmac
import json

from .application_versions import ApplicationVersion,ApplicationVersions,_digest,_uuid
from .backup_requests import _encoded,_identity
from .coordinator import OperationPermit
from .managed_local_application import _job,application_result
from .state import InstallConflict


@dataclass(frozen=True)
class NativeApplicationHead:
    installation_id:str
    instance_id:str
    release_digest:str
    epoch:int
    initialization_fingerprint:str

    def __post_init__(self):
        import re
        if (not _uuid(self.installation_id) or not isinstance(self.instance_id,str)
                or not re.fullmatch('[A-Za-z0-9._-]{1,100}',self.instance_id)
                or not _digest(self.release_digest) or type(self.epoch) is not int or not 1<=self.epoch<2**63
                or not _digest(self.initialization_fingerprint)):
            raise ValueError('原应用的数据库执行身份或代次无效。')


def _original(queue,db,identity,native,observed,*,historical=False):
    row=db.execute('SELECT * FROM restore_resume_request WHERE id=?',[identity]).fetchone()
    if row is None:raise InstallConflict('原应用启动记录不存在。')
    row=queue._authenticated(row)
    if row['action']!='start_local' or row['status']!='succeeded':
        raise InstallConflict('只能登记原已核对成功的本地应用。')
    job=_job(queue,row);result=application_result(queue,row)
    origin=queue.restores._authenticated(db.execute('SELECT * FROM restore_request WHERE id=?',[row['restore_id']]).fetchone())
    if (origin['result_doc'] is None or not hmac.compare_digest(origin['result_hash'] or '',
            queue.restores._hash({'input_hash':origin['input_hash'],'result_doc':origin['result_doc']}))):
        raise InstallConflict('原恢复完成凭据无法认证。')
    queue.restores._checked_result(origin,json.loads(origin['result_doc']))
    target,source=json.loads(origin['target_doc']),json.loads(origin['source_doc'])
    state=db.execute('SELECT * FROM maintenance_operation WHERE id=?',[origin['id']]).fetchone()
    if ((not historical and (state is None or (state['kind'],state['state'],state['phase'],state['epoch'])
            !=('restore','awaiting_cutover','local_ready',row['expected_epoch']+1)))
            or job['restore_hash']!=origin['input_hash'] or job['restore_result_hash']!=origin['result_hash']):
        raise InstallConflict('原应用不在当前已就绪的恢复代次。')
    original_activation=job['activation']
    activation=queue.activations._authenticated(db.execute('SELECT * FROM restore_activation_request WHERE id=?',
        [original_activation['id']]).fetchone())
    if (any(activation[key]!=value for key,value in original_activation.items())
            or activation['restore_id']!=origin['id'] or activation['installation_id']!=origin['installation_id']
            or activation['restore_hash']!=origin['input_hash'] or activation['restore_result_hash']!=origin['result_hash']
            or activation['status']!='succeeded' or activation['result_doc'] is None
            or not hmac.compare_digest(activation['result_hash'] or '',queue.activations._hash({
                'input_hash':activation['input_hash'],'result_doc':activation['result_doc']}))):
        raise InstallConflict('原本地启用完成凭据无法认证。')
    queue.activations._checked_result(activation,json.loads(activation['result_doc']))
    expected={key:job[key] for key in ('name','image','network_id','loopback_port','environment_hash')}
    expected.update(container_id=result['container_id'],health=result['health'])
    if (observed!=expected or (native.installation_id,native.instance_id,native.release_digest)
            !=(source['origin_installation_id'],source['business_instance_id'],source['release_digest'])
            or job['business_instance_id']!=native.instance_id or job['release_digest']!=native.release_digest):
        raise InstallConflict('原运行容器、公开入口或数据库身份与认证启动记录不符。')
    proof={'restore_input':origin['input_hash'],'restore_result':origin['result_hash'],
        'activation':original_activation,'application_input':row['input_hash'],
        'application_result':row['result_hash'],'initialization':native.initialization_fingerprint}
    origin_hash=hmac.digest(queue.restores.coordinator.key,b'application-origin-v1\0'+_encoded(proof),'sha256').hex()
    return ApplicationVersion(deployment_id=target['deployment_id'],business_instance_id=native.instance_id,
        installation_id=native.installation_id,restore_id=origin['id'],application_request_id=row['id'],
        generation_id=row['id'],sequence=0,release_digest=native.release_digest,image_id=job['image'],
        network_id=job['network_id'],container_id=result['container_id'],loopback_port=job['loopback_port'],
        pg_epoch=native.epoch,root_epoch=row['expected_epoch']+1,environment_hash=job['environment_hash'],
        origin_hash=origin_hash,previous_hash=None,transition_hash=None)


@dataclass(frozen=True)
class RestoredApplicationOrigin:
    """Historical authenticated inputs, never current runtime or execution proof."""
    initial_version:ApplicationVersion
    binding:object=field(repr=False)
    source:dict=field(repr=False)
    target:dict=field(repr=False)
    input_hash:str


def restored_application_provenance(queue,version,initialization_fingerprint,*,permit):
    """Authenticate the immutable original lineage after current versions move.

    Requires the exact current root head and operation permit. Historical
    startup/activation/restore records are authenticated with their original
    contracts. They do not pretend an old CID is still running, or require a
    completed restore's old phase while an authorized upgrade is in progress.
    """
    from .restore_contract import RestoreBinding
    if (not isinstance(version,ApplicationVersion) or version.restore_id is None
            or not _digest(initialization_fingerprint) or not isinstance(permit,OperationPermit)
            or permit.coordinator is not queue.restores.coordinator):
        raise ValueError('当前恢复应用需要明确的原身份和部署互斥授权。')
    permit.check(queue.store)
    versions=ApplicationVersions(queue.restores.coordinator)
    with queue.store._write() as db:
        permit.check(queue.store)
        history,_=versions._history(db,version.deployment_id)
        if not history or history[-1]['version']!=json.loads(version.document()):
            raise InstallConflict('旧版本不能解析当前部署资源。')
        initial=ApplicationVersion(**history[0]['version'])
        row=queue._authenticated(db.execute('SELECT * FROM restore_resume_request WHERE id=?',
            [initial.application_request_id]).fetchone())
        job=_job(queue,row);result=application_result(queue,row)
        observed={key:job[key] for key in ('name','image','network_id','loopback_port','environment_hash')}
        observed.update(container_id=result['container_id'],health=result['health'])
        native=NativeApplicationHead(initial.installation_id,initial.business_instance_id,
            initial.release_digest,initial.pg_epoch,initialization_fingerprint)
        if _original(queue,db,row['id'],native,observed,historical=True)!=initial:
            raise InstallConflict('当前应用的原初始化身份或历史来源已变化。')
        origin=queue.restores._authenticated(db.execute('SELECT * FROM restore_request WHERE id=?',
            [initial.restore_id]).fetchone())
        return RestoredApplicationOrigin(initial,RestoreBinding(**json.loads(origin['result_doc'])['binding']),
            json.loads(origin['source_doc']),json.loads(origin['target_doc']),origin['input_hash'])


def enroll_restored_application(queue,application_id,native,observed,*,permit):
    if not isinstance(native,NativeApplicationHead) or not isinstance(observed,dict):
        raise ValueError('登记原应用要求明确的原运行和数据库观察。')
    if not isinstance(permit,OperationPermit) or permit.coordinator is not queue.restores.coordinator:
        raise ValueError('原应用登记需要当前部署执行授权。')
    permit.check(queue.store)
    identity=_identity(application_id)
    versions=ApplicationVersions(queue.restores.coordinator)
    # Resolve/create all helper stores outside the SQLite write scope. Their
    # lazy constructors must not recursively acquire this very same write lock.
    versions._authority(permit,lambda db,value:None)
    with queue.store._write() as db:
        permit.check(queue.store)
        version=_original(queue,db,identity,native,observed)
    def validate(db,current):
        if _original(queue,db,identity,native,observed)!=current:
            raise InstallConflict('原应用在登记期间已经变化。')
    return versions.seed(version,permit=permit,validate=validate)
