"""Authenticated append-only application generations and an atomic current head.

This is the root controller's journal, not runtime/PG observation or Web
authorization. The OS-leased worker must prove the original resources and pass
a same-transaction current-authority validator before enrolling/publishing.
Original install/restore/start receipts are never rewritten by this store.
"""
from dataclasses import asdict,dataclass
import hashlib
import hmac
import json
import re
import sqlite3
import uuid

from .coordinator import InstallCoordinator,OperationPermit
from .state import InstallConflict
from .upgrade_contract import ReleaseTransition,parse_transition


def _encode(value):
    return json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode()


def _uuid(value):
    try:return isinstance(value,str) and str(uuid.UUID(value))==value
    except (ValueError,TypeError,AttributeError):return False


def _digest(value):
    return isinstance(value,str) and re.fullmatch('[a-f0-9]{64}',value) is not None


@dataclass(frozen=True)
class ApplicationVersion:
    deployment_id:str
    business_instance_id:str
    installation_id:str
    restore_id:str|None
    application_request_id:str
    generation_id:str
    sequence:int
    release_digest:str
    image_id:str
    network_id:str
    container_id:str
    loopback_port:int
    pg_epoch:int
    root_epoch:int
    environment_hash:str
    origin_hash:str
    previous_hash:str|None
    transition_hash:str|None

    def __post_init__(self):
        if (any(not isinstance(value,str) or not re.fullmatch('[A-Za-z0-9._-]{1,100}',value)
                for value in (self.deployment_id,self.business_instance_id))
                or (self.restore_id is not None and (not _uuid(self.restore_id)
                    or self.deployment_id==self.business_instance_id))
                or not all(_uuid(value) for value in (self.installation_id,
                    self.application_request_id,self.generation_id))
                or type(self.sequence) is not int or not 0<=self.sequence<2**63-1
                or any(type(value) is not int or not 1<=value<2**63 for value in (self.pg_epoch,self.root_epoch))
                or type(self.loopback_port) is not int or not 1024<=self.loopback_port<=65535
                or not all(_digest(value) for value in (self.release_digest,self.network_id,self.container_id,
                    self.environment_hash,self.origin_hash))
                or not isinstance(self.image_id,str) or not re.fullmatch('sha256:[a-f0-9]{64}',self.image_id)):
            raise ValueError('应用版本的原部署、身份、容器或代次无效。')
        if self.sequence==0:
            valid=self.generation_id==self.application_request_id and self.previous_hash is None and self.transition_hash is None
        else:
            valid=(self.generation_id!=self.application_request_id and _digest(self.previous_hash) and _digest(self.transition_hash))
        if not valid:raise ValueError('应用版本必须绑定原启动或明确的后续版本切换。')

    def document(self):return _encode(asdict(self))


_BINDING=('deployment_id','business_instance_id','installation_id','restore_id',
    'application_request_id','network_id','loopback_port','origin_hash')


class ApplicationVersions:
    def __init__(self,coordinator,*,readonly=False):
        if not isinstance(coordinator,InstallCoordinator):
            raise ValueError('应用版本日志只能使用既有部署控制器。')
        self.coordinator,self.store=coordinator,coordinator.store
        if type(readonly) is not bool:raise ValueError('版本读取模式无效。')
        if readonly:return
        with self.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS application_version (
                deployment_id TEXT NOT NULL,sequence INTEGER NOT NULL,generation_id TEXT NOT NULL UNIQUE,
                document TEXT NOT NULL,fingerprint TEXT NOT NULL,transition_document TEXT,
                PRIMARY KEY(deployment_id,sequence))''')
            db.execute('''CREATE TABLE IF NOT EXISTS application_version_head (
                deployment_id TEXT PRIMARY KEY,sequence INTEGER NOT NULL,fingerprint TEXT NOT NULL,
                authentication TEXT NOT NULL)''')
            from .compensated_versions import initialize
            initialize(db)

    def _mac(self,domain,body):
        return hmac.digest(self.coordinator.key,domain+body,'sha256').hex()

    def _fingerprint(self,version):
        return self._mac(b'application-version-v1\0',version.document())

    def _head_mac(self,deployment,sequence,fingerprint):
        return self._mac(b'application-version-head-v1\0',_encode({
            'deployment_id':deployment,'sequence':sequence,'fingerprint':fingerprint}))

    @staticmethod
    def _link(previous,current,transition):
        if (not isinstance(transition,ReleaseTransition)
                or any(getattr(current,key)!=getattr(previous,key) for key in _BINDING)
                or current.sequence!=previous.sequence+1 or current.root_epoch<=previous.root_epoch
                or current.generation_id!=transition.request_id
                or current.transition_hash!=hashlib.sha256(transition.document()).hexdigest()
                or (transition.installation_id,transition.instance_id,transition.from_release,
                    transition.to_release,transition.from_epoch,transition.to_epoch)
                   !=(previous.installation_id,previous.business_instance_id,previous.release_digest,
                    current.release_digest,previous.pg_epoch,current.pg_epoch)
                or current.container_id==previous.container_id or current.image_id==previous.image_id):
            raise InstallConflict('新应用版本未绑定原部署、当前PG代次或新的明确容器。')

    def _history(self,db,deployment):
        if not isinstance(deployment,str) or not re.fullmatch('[A-Za-z0-9._-]{1,100}',deployment):
            raise ValueError('应用部署标识无效。')
        rows=db.execute('SELECT * FROM application_version WHERE deployment_id=? ORDER BY sequence',[deployment]).fetchall()
        from .compensated_versions import records,verify_link
        bridges=records(self,db,deployment);remaining=set(bridges)
        result=[];transitions={};previous=None
        for sequence,row in enumerate(rows):
            try:
                version=ApplicationVersion(**json.loads(row['document']))
                fingerprint=self._fingerprint(version)
                if (version.document().decode()!=row['document'] or row['sequence']!=sequence
                        or version.sequence!=sequence or version.deployment_id!=deployment
                        or version.generation_id!=row['generation_id']
                        or not hmac.compare_digest(fingerprint,row['fingerprint'])):
                    raise ValueError('Changed application version')
                transition=None
                if sequence==0:
                    if row['transition_document'] is not None or version.generation_id in bridges:raise ValueError('Unexpected initial transition')
                else:
                    transition=parse_transition(row['transition_document'])
                    if transition.document().decode()!=row['transition_document']:raise ValueError('Changed transition')
                    bridge=bridges.get(version.generation_id)
                    if bridge is None:self._link(previous,version,transition)
                    else:
                        original=verify_link(self,previous,version,transition,bridge,transitions)
                        transitions[original.request_id]=original;remaining.remove(version.generation_id)
                    if version.previous_hash!=result[-1]['fingerprint']:raise ValueError('Broken original chain')
                    self._rollback(transition,transitions)
                    transitions[transition.request_id]=transition
                result.append({'version':asdict(version),'fingerprint':fingerprint})
                previous=version
            except (ValueError,TypeError,KeyError,UnicodeError):
                raise InstallConflict('原应用版本历史无法认证，未采用或改写。') from None
        if remaining:raise InstallConflict('存在没有实际应用发布的补偿记录。')
        head=db.execute('SELECT * FROM application_version_head WHERE deployment_id=?',[deployment]).fetchone()
        if not rows and head is None:return [],transitions
        if (head is None or not rows or type(head['sequence']) is not int
                or head['sequence']!=len(rows)-1 or head['fingerprint']!=result[-1]['fingerprint']
                or not hmac.compare_digest(head['authentication'],self._head_mac(deployment,head['sequence'],head['fingerprint']))):
            raise InstallConflict('当前版本指针与完整原历史不一致，未回退到旧指针。')
        return result,transitions

    @staticmethod
    def _rollback(transition,transitions):
        if transition.mode!='rollback':return
        forward=transitions.get(transition.reverts)
        if (forward is None or forward.mode!='upgrade'
                or (transition.from_release,transition.to_release,transition.from_epoch,transition.schema_hash)
                   !=(forward.to_release,forward.from_release,forward.to_epoch,forward.schema_hash)):
            raise InstallConflict('回退必须绑定当前原升级及其精确兼容合同。')

    def history(self,deployment):
        with self.store._write() as db:return self._history(db,deployment)[0]

    def head(self,deployment):
        history=self.history(deployment)
        return history[-1] if history else None

    def compensation(self,deployment,generation_id):
        from .compensated_versions import records
        with self.store._write() as db:
            self._history(db,deployment)
            return records(self,db,deployment).get(generation_id)

    def append_compensated(self,version,original,compensation,original_receipt,compensation_receipt,health,
            *,expected_head,permit,validate):
        from .compensated_versions import append
        return append(self,version,original,compensation,original_receipt,compensation_receipt,health,
            expected_head=expected_head,permit=permit,validate=validate)

    def _authority(self,permit,validate):
        if (not isinstance(permit,OperationPermit) or permit.coordinator is not self.coordinator
                or not callable(validate)):
            raise ValueError('发布应用版本需要当前部署互斥授权和原资源验证。')
        permit.check(self.store)

    def _insert(self,db,version,transition):
        fingerprint=self._fingerprint(version)
        db.execute('INSERT INTO application_version VALUES(?,?,?,?,?,?)',[
            version.deployment_id,version.sequence,version.generation_id,version.document().decode(),
            fingerprint,transition.document().decode() if transition is not None else None])
        return {'version':asdict(version),'fingerprint':fingerprint}

    def _advance_head(self,db,version,result,expected_head):
        advanced=db.execute('''UPDATE application_version_head SET sequence=?,fingerprint=?,authentication=?
            WHERE deployment_id=? AND sequence=? AND fingerprint=?''',[
            version.sequence,result['fingerprint'],self._head_mac(version.deployment_id,version.sequence,result['fingerprint']),
            version.deployment_id,version.sequence-1,expected_head])
        if advanced.rowcount!=1:raise InstallConflict('原应用指针未按本次版本原子更新。')

    def seed(self,version,*,permit,validate):
        self._authority(permit,validate)
        if not isinstance(version,ApplicationVersion) or version.sequence!=0:
            raise ValueError('只能登记已核实的原始应用，不可创建替代初始版本。')
        try:
            with self.store._write() as db:
                permit.check(self.store);validate(db,version)
                history,_=self._history(db,version.deployment_id)
                if history:
                    if len(history)!=1 or history[0]['version']!=asdict(version):
                        raise InstallConflict('已有当前应用版本，不能重新登记或覆盖原身份。')
                    return history[0]
                result=self._insert(db,version,None)
                db.execute('INSERT INTO application_version_head VALUES(?,?,?,?)',[
                    version.deployment_id,0,result['fingerprint'],self._head_mac(version.deployment_id,0,result['fingerprint'])])
                return result
        except sqlite3.Error:
            raise InstallConflict('原应用版本未完整持久化；未发布新指针。') from None

    def append(self,version,transition,receipt,health,*,expected_head,permit,validate):
        self._authority(permit,validate)
        if (not isinstance(version,ApplicationVersion) or not isinstance(transition,ReleaseTransition)
                or not _digest(expected_head) or expected_head!=version.previous_hash):
            raise ValueError('版本发布缺少明确原指针或封闭转换合同。')
        expected={'request_id':transition.request_id,'installation_id':transition.installation_id,
            'instance_id':transition.instance_id,'release_digest':transition.to_release,
            'epoch':transition.to_epoch,'fingerprint':hashlib.sha256(transition.document()).hexdigest()}
        if (not isinstance(receipt,dict) or set(receipt)!=set(expected)|{'replayed'}
                or type(receipt['epoch']) is not int or type(receipt['replayed']) is not bool
                or any(receipt[key]!=value for key,value in expected.items())
                or health!={'status':'ready','instance_id':version.business_instance_id,'release_digest':version.release_digest}):
            raise ValueError('PG原回执或新应用健康事实不匹配。')
        try:
            with self.store._write() as db:
                permit.check(self.store);validate(db,version)
                history,transitions=self._history(db,version.deployment_id)
                if not history:raise InstallConflict('原应用版本尚未登记。')
                previous=history[-1]
                if previous['version']['generation_id']==version.generation_id:
                    if previous['version']!=asdict(version) or transitions.get(transition.request_id)!=transition:
                        raise InstallConflict('同一版本请求不能采用不同结果。')
                    return previous
                if previous['fingerprint']!=expected_head:
                    raise InstallConflict('当前版本已变化，旧请求不能覆盖。')
                self._link(ApplicationVersion(**previous['version']),version,transition)
                self._rollback(transition,transitions)
                result=self._insert(db,version,transition)
                self._advance_head(db,version,result,expected_head)
                return result
        except sqlite3.Error:
            raise InstallConflict('新应用版本未完整持久化；原指针保留。') from None
