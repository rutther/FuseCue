"""Root-only reattachment census, append-only approval, historical comparisons.

Only fixed existing inspectors run in the private census context. This context
collects precise old/live pairs; it never changes discover(), returns an old
identity, writes a deployment, or authorizes ordinary operations. Only a freshly
repeated complete census plus an exact Root confirmation can commit a record.
"""
from contextlib import contextmanager,nullcontext
from contextvars import ContextVar
from dataclasses import asdict
import hashlib
import hmac
import json
import os
from pathlib import Path
import stat
import time
import uuid

from .coordinator import InstallCoordinator,OperationPermit
from .signatures import canonical
from .storage_reattachment import DOMAIN,_binding,verify_reattachment

_CENSUS=ContextVar('siteos_private_storage_census',default=None)
_PROPOSAL=DOMAIN+b'proposal\0'


def require_normal_storage_execution():
    if _CENSUS.get() is not None:raise ValueError('存储现场核验不能执行部署或容器变更。')


def _host():
    boot=Path('/proc/sys/kernel/random/boot_id').read_text(encoding='ascii').strip()
    if str(uuid.UUID(boot))!=boot:raise ValueError('无法核对当前启动身份。')
    return boot,Path('/proc/1/ns/mnt').stat().st_ino


def _anchor(coordinator,*,db=None,deployment_id=None):
    from .application_versions import ApplicationVersions
    from .control_readonly import ReadOnlyControlStore
    if db is None:
        with ReadOnlyControlStore(coordinator.store.root)._write() as reader:
            return _anchor(coordinator,db=reader,deployment_id=deployment_id)
    history=ApplicationVersions(coordinator,readonly=True)._history(db,deployment_id or coordinator.storage.target_instance)[0]
    if not history:raise ValueError('没有可认证的原应用来源。')
    # Initial version includes its original MACed provenance. The fixed census
    # subsequently authenticates its original installation/restore inputs too.
    return hashlib.sha256(canonical(history[0])).hexdigest(),history[-1]


class _Census:
    def __init__(self,coordinator,permit,deployment_id):
        self.coordinator,self.permit=coordinator,permit;self._pairs={}
        self.deployment_id=deployment_id

    @property
    def bindings(self):return [json.loads(body) for _,body in sorted(self._pairs.items())]

    def compare(self,coordinator,deployment_id,value):
        if coordinator is not self.coordinator or deployment_id!=self.deployment_id:return False
        self.permit.check(coordinator.store)
        body=_binding(value)
        owner=canonical({k:value[k] for k in ('owner_kind','owner_id','contract_hash','role','target','path')})
        if owner in self._pairs and self._pairs[owner]!=body:
            raise ValueError('核验期间同一历史目录出现不同现场。')
        self._pairs[owner]=body
        return True


@contextmanager
def census_scope(coordinator,permit,*,deployment_id=None):
    """Internal observation scope, never accepted by an RPC or write worker."""
    if (not isinstance(coordinator,InstallCoordinator) or not isinstance(permit,OperationPermit)
            or permit.coordinator is not coordinator or _CENSUS.get() is not None):
        raise ValueError('存储现场核验必须属于唯一原部署互斥。')
    permit.check(coordinator.store);collector=_Census(coordinator,permit,deployment_id or coordinator.storage.target_instance)
    token=_CENSUS.set(collector)
    try:yield collector
    finally:_CENSUS.reset(token)


def historical_identity_matches(coordinator,*,owner_kind,owner_id,contract_hash,role,target,path,historical,actual,deployment_id=None):
    if historical==actual:return True
    if not isinstance(coordinator,InstallCoordinator):return False
    deployment_id=deployment_id or coordinator.storage.target_instance
    value={'owner_kind':owner_kind,'owner_id':owner_id,'contract_hash':contract_hash,
        'role':role,'target':target,'path':str(path),'historical':historical,'actual':actual}
    collector=_CENSUS.get()
    if collector is not None:return collector.compare(coordinator,deployment_id,value)
    from .control_readonly import ReadOnlyControlStore
    with ReadOnlyControlStore(coordinator.store.root)._write() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='storage_reattachment_record'").fetchone():
            return False
        row=db.execute('SELECT document,authentication FROM storage_reattachment_record WHERE deployment_id=? ORDER BY seq DESC LIMIT 1',
            [deployment_id]).fetchone()
        if row is None:return False
        guard,_=_anchor(coordinator,db=db,deployment_id=deployment_id)
    boot,namespace=_host()
    proof=verify_reattachment(row['document'].encode(),row['authentication'],coordinator.key,
        deployment_id=deployment_id,installation_guard=guard,
        boot_id=boot,mount_namespace=namespace)
    return proof.matches(**value)


class StorageReattachments:
    def __init__(self,agent,*,deployment_id=None):
        from .agent import DeploymentAgent
        if not isinstance(agent,DeploymentAgent):raise ValueError('接续必须使用已配置的原部署代理。')
        self.agent,self.coordinator,self.store=agent,agent.coordinator,agent.store
        self.deployment_id=deployment_id or self.coordinator.storage.target_instance
        self.queue=agent.application_upgrades
        # Initialize lazy tables outside any later Root write transaction.
        self.queue.published_cleanup;self.queue.compensation_cleanup

    def _root_lease(self,lease):
        from .agent import AgentLease
        if (os.name!='posix' or os.geteuid()!=0 or not isinstance(lease,AgentLease)
                or lease.root!=self.store.root or lease.fd is None):
            raise ValueError('接续批准需要Root及原代理的实际OS租约。')
        opened=os.fstat(lease.fd);saved=(self.store.root/'agent.lock').lstat()
        if ((opened.st_dev,opened.st_ino)!=(saved.st_dev,saved.st_ino)
                or not stat.S_ISREG(saved.st_mode) or saved.st_nlink!=1):
            raise ValueError('原代理租约文件发生变化。')

    def _initialize(self):
        with self.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS storage_reattachment_proposal(
                id TEXT PRIMARY KEY,document TEXT NOT NULL,authentication TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS storage_reattachment_record(
                seq INTEGER PRIMARY KEY,id TEXT NOT NULL UNIQUE,deployment_id TEXT NOT NULL,document TEXT NOT NULL,
                authentication TEXT NOT NULL,committed_at REAL NOT NULL)''')

    def _collect(self,lease,*,permit=None):
        from .application_versions import ApplicationVersion
        from .execution_resources import directory_identity
        from .restored_upgrade_inspector import RestoredDeploymentInspector
        self._root_lease(lease);c=self.coordinator
        with (c.exclusive_operation() if permit is None else nullcontext(permit)) as permit:
            if not isinstance(permit,OperationPermit) or permit.coordinator is not c:
                raise ValueError('现场核验不属于原部署互斥。')
            permit.check(self.store)
            guard,head=_anchor(c,deployment_id=self.deployment_id);version=ApplicationVersion(**head['version']);host=_host()
            if c.capacity is None:raise ValueError('未配置共享容量账本，不能核对重启后的旧执行者。')
            capacity=c.capacity.summary()
            if capacity.get('reconciliation_required') or capacity['active_operations']:
                raise ValueError('原容量仍有待核对预留，不能批准新的挂载身份。')
            with self.store._write() as db:self.queue._ready_root(db,version)
            with census_scope(c,permit,deployment_id=self.deployment_id) as collector:
                # One shared full production inspector: original provenance,
                # actual native PG/roles/media, current and retained containers,
                # exact archive/key checks and complete host inventory.
                observation=RestoredDeploymentInspector(self.agent.restore_resumes,self.queue.catalog).inspect(version,permit=permit)
                producer=self.agent._upgrade_backup_preparer
                if producer is None or producer.storage is None:
                    raise ValueError('没有原私有批准备份目标，接续范围不完整。')
                storage=producer.storage.observe(observation.components,permit=permit)
                roots={name:{'path':str(path),**directory_identity(path)} for name,path in storage.roots.items()}
                bindings=collector.bindings
            if not bindings:raise ValueError('没有需要Root重新确认的历史挂载变化。')
            for binding in bindings:
                if directory_identity(Path(binding['path']))!=binding['actual']:
                    raise ValueError('现场核验后目录或挂载再次变化。')
            if _host()!=host or _anchor(c,deployment_id=self.deployment_id)!=(guard,head):raise ValueError('完整核验期间启动身份或当前版本变化。')
            if c.capacity.summary().get('active_operations'):raise ValueError('完整核验期间出现其他容量任务。')
            witness={'head':head,'inventory':asdict(observation.inventory),'actual_roots':roots,
                'initial_anchor':guard,'policy_digest':hashlib.sha256(canonical(producer.storage._policy)).hexdigest()}
            return {'installation_guard':guard,'current_boot':host[0],'mount_namespace':host[1],
                'bindings':bindings,'census_digest':hashlib.sha256(canonical(witness)).hexdigest()}

    def prepare(self,lease):
        facts=self._collect(lease);self._initialize()
        with self.store._write() as db:
            previous=db.execute('SELECT document,authentication FROM storage_reattachment_record WHERE deployment_id=? ORDER BY seq DESC LIMIT 1',
                [self.deployment_id]).fetchone()
            predecessor=None
            if previous is not None:
                body=previous['document'].encode()
                if not hmac.compare_digest(previous['authentication'],hmac.digest(self.coordinator.key,DOMAIN+body,'sha256').hex()):
                    raise ValueError('原存储接续链无法认证。')
                predecessor=hashlib.sha256(body).hexdigest()
            record={'schema_version':1,'id':str(uuid.uuid4()),'deployment_id':self.deployment_id,
                **facts,'approval_digest':hashlib.sha256(b'Root confirmation required\0'+canonical(facts)).hexdigest(),
                'predecessor_digest':predecessor,'created_at':int(time.time())}
            body=canonical(record);digest=hashlib.sha256(body).hexdigest()
            db.execute('INSERT INTO storage_reattachment_proposal VALUES(?,?,?)',
                [record['id'],body.decode(),hmac.digest(self.coordinator.key,_PROPOSAL+body,'sha256').hex()])
        return {'id':record['id'],'proposal_digest':digest,'binding_count':len(facts['bindings']),
            'head_witness':facts['census_digest'],'committed':False}

    def approve(self,lease,identity,*,expected_digest,confirmation):
        self._root_lease(lease)
        if str(uuid.UUID(identity))!=identity or confirmation!='APPROVE OBSERVED STORAGE REATTACHMENT '+expected_digest:
            raise ValueError('必须明确确认原核验摘要，不能自动采纳重启挂载。')
        with self.store._write() as db:
            row=db.execute('SELECT * FROM storage_reattachment_proposal WHERE id=?',[identity]).fetchone()
        if row is None:raise ValueError('原存储现场核验不存在。')
        body=row['document'].encode()
        if (hashlib.sha256(body).hexdigest()!=expected_digest
                or not hmac.compare_digest(row['authentication'],hmac.digest(self.coordinator.key,_PROPOSAL+body,'sha256').hex())):
            raise ValueError('原核验摘要或Root记录认证失败。')
        record=json.loads(body)
        with self.coordinator.exclusive_operation() as permit:
            facts=self._collect(lease,permit=permit)
            if any(record[key]!=facts[key] for key in facts):raise ValueError('现场已变化，请重新核验，未批准旧结果。')
            # An approved record has a different domain from an unapproved proposal.
            authentication=hmac.digest(self.coordinator.key,DOMAIN+body,'sha256').hex()
            verify_reattachment(body,authentication,self.coordinator.key,deployment_id=self.deployment_id,
                installation_guard=facts['installation_guard'],boot_id=facts['current_boot'],mount_namespace=facts['mount_namespace'])
            with self.store._write() as db:
                latest=db.execute('SELECT document FROM storage_reattachment_record WHERE deployment_id=? ORDER BY seq DESC LIMIT 1',
                    [self.deployment_id]).fetchone()
                latest_digest=None if latest is None else hashlib.sha256(latest['document'].encode()).hexdigest()
                existing=db.execute('SELECT document,authentication FROM storage_reattachment_record WHERE id=?',[identity]).fetchone()
                if existing is not None:
                    if (existing['document'],existing['authentication'])!=(body.decode(),authentication):raise ValueError('原接续提交已变化。')
                else:
                    if latest_digest!=record['predecessor_digest']:raise ValueError('存储接续链已前进，未覆盖新结果。')
                    db.execute('INSERT INTO storage_reattachment_record(id,deployment_id,document,authentication,committed_at) VALUES(?,?,?,?,?)',
                        [identity,self.deployment_id,body.decode(),authentication,time.time()])
        return {'id':identity,'record_digest':expected_digest,'binding_count':len(facts['bindings']),'committed':True}
