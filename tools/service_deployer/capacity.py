"""Shared deployment-side capacity reservations, not filesystem/project quotas.

All agents on one host must use the same private ledger and host identity.
Reservations count remaining phase budgets; completed writes are already in
statvfs free space. Interrupted claims never expire on a wall-clock timer.
"""
from contextlib import contextmanager
from dataclasses import dataclass,field
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import uuid

from .storage import _checked_directory

PHASES=('provision','migrate','initialize','health')
LIMIT=2**60


class CapacityError(ValueError):
    pass


def load_capacity_policy(path):
    """Bootstrap-safe private JSON reader: no website, Django, or DB dependency."""
    from .control_files import file_bytes
    def unique(pairs):
        result={}
        for key,value in pairs:
            if key in result:raise CapacityError('容量策略包含重复字段。')
            result[key]=value
        return result
    try:
        value=json.loads(file_bytes(Path(path),private=True,limit=65536),object_pairs_hook=unique)
    except (ValueError,UnicodeError):
        raise CapacityError('容量策略不是有效的私有JSON配置。') from None
    if not isinstance(value,dict) or type(value.get('schema_version')) is not int or value['schema_version']!=1:
        raise CapacityError('容量策略版本无效。')
    value.pop('schema_version')
    validate_capacity_policy(value,{'managed':{'kind':'managed'}})
    return value


def bind_budget(plan,budget):
    """Bind trusted purpose estimates to approved target IDs; never browser bytes."""
    if not isinstance(budget,dict) or set(budget)!=set(PHASES):
        raise CapacityError('需要完整的部署阶段预算。')
    result={phase:{} for phase in PHASES};total=0
    for phase,values in budget.items():
        if not isinstance(values,dict) or len(values)>5:raise CapacityError('阶段预算无效。')
        for purpose,amount in values.items():
            if (purpose not in plan.get('storage',{}) or not isinstance(amount,dict)
                    or set(amount)!={'bytes','inodes'} or any(not _number(v) for v in amount.values())):
                raise CapacityError('预算必须对应此部署方式的存储用途。')
            target=plan['storage'][purpose]
            entry=result[phase].setdefault(target,{'bytes':0,'inodes':0})
            for key in entry:entry[key]+=amount[key];total+=amount[key]
    if not 0<total<=LIMIT:raise CapacityError('容量预算为空或超出限制。')
    return result


def validate_capacity_policy(config,targets):
    if (not isinstance(config,dict) or set(config)!={'root','host_id','headroom_bytes','budgets'}
            or not isinstance(config['root'],str) or not Path(config['root']).is_absolute()
            or any(c in config['root'] for c in '\r\n\0,')
            or not isinstance(config['host_id'],str) or not re.fullmatch('[A-Za-z0-9._-]{1,120}',config['host_id'])
            or not _number(config['headroom_bytes'])
            or not isinstance(config['budgets'],dict) or set(config['budgets'])!=set(targets)):
        raise CapacityError('共享容量配置必须为每个部署目标明确指定预算。')
    for key,spec in config['budgets'].items():
        if (not isinstance(spec,dict) or set(spec)!={'basis','phases'} or not isinstance(spec['basis'],str)
                or not 1<=len(spec['basis'])<=240 or any(ord(c)<32 for c in spec['basis'])):
            raise CapacityError('容量预算必须记录其测量依据。')
        purposes=('program','media','temporary','backup')+(('database',) if targets[key].get('kind')=='managed' else ())
        bind_budget({'storage':{purpose:'approved' for purpose in purposes}},spec['phases'])
    return {key:value['phases'] for key,value in config['budgets'].items()}


def configured_capacity(config,targets):
    budgets=validate_capacity_policy(config,targets)
    ledger=CapacityLedger(config['root'],config['host_id'],headroom_bytes=config['headroom_bytes'])
    return ledger,budgets


def _encoded(value):
    return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False)


def _number(value):
    return type(value) is int and 0<=value<=LIMIT


def host_boot_id():
    try:
        value=Path('/proc/sys/kernel/random/boot_id').read_text(encoding='ascii').strip()
        if str(uuid.UUID(value))!=value:raise ValueError()
        return value
    except (OSError,ValueError):
        raise CapacityError('无法核对目标主机启动身份。') from None


@dataclass(frozen=True)
class CapacityGrant:
    operation_id:str
    epoch:int
    token:str=field(repr=False)


class CapacityLedger:
    def __init__(self,root,host_id,*,boot_id=None,headroom_bytes=0):
        if (not isinstance(host_id,str) or not re.fullmatch('[A-Za-z0-9._-]{1,120}',host_id)
                or not _number(headroom_bytes)):
            raise CapacityError('共享容量账本的主机身份或余量无效。')
        self.root=Path(root)
        _checked_directory(self.root.parent)
        self.root.mkdir(mode=0o700,exist_ok=True)
        _checked_directory(self.root)
        row=self.root.stat()
        if os.name=='posix' and (row.st_uid!=os.geteuid() or stat.S_IMODE(row.st_mode)!=0o700):
            raise CapacityError('共享容量账本必须仅部署身份可访问。')
        self.identity=(row.st_dev,row.st_ino)
        self.path=self.root/'capacity.sqlite3'
        self.host_id,self.boot_id,self.headroom_bytes=host_id,boot_id or host_boot_id(),headroom_bytes
        if str(uuid.UUID(self.boot_id))!=self.boot_id:raise CapacityError('主机启动身份无效。')
        try:
            fd=os.open(self.path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        except FileExistsError:pass
        else:os.close(fd)
        with self._write() as db:
            db.execute('CREATE TABLE IF NOT EXISTS capacity_metadata (key TEXT PRIMARY KEY,value TEXT NOT NULL)')
            db.execute('''CREATE TABLE IF NOT EXISTS capacity_claim (
                operation_id TEXT PRIMARY KEY,instance_id TEXT NOT NULL,epoch INTEGER NOT NULL,
                token_hash TEXT NOT NULL,plan TEXT NOT NULL,fingerprint TEXT NOT NULL,
                cursor INTEGER NOT NULL CHECK(cursor BETWEEN 0 AND 4),
                state TEXT NOT NULL CHECK(state IN ('active','finished')))''')
            db.execute("CREATE INDEX IF NOT EXISTS capacity_active ON capacity_claim(state) WHERE state='active'")
            previous=dict(db.execute('SELECT key,value FROM capacity_metadata'))
            metadata={'host_id':self.host_id,'boot_id':self.boot_id,'headroom_bytes':str(headroom_bytes)}
            if previous and previous!=metadata:
                active=db.execute("SELECT count(*) FROM capacity_claim WHERE state='active'").fetchone()[0]
                if previous.get('host_id')!=host_id:
                    raise CapacityError('容量账本属于另一主机，不能接管。')
                # Keep the control plane readable after a reboot. Writes stay
                # fenced until original holds/mounts are explicitly reconciled.
                if active:metadata=previous
            for key,value in metadata.items():
                db.execute('INSERT OR REPLACE INTO capacity_metadata VALUES (?,?)',(key,value))

    def _checked_file(self):
        _checked_directory(self.root)
        row=self.root.stat();file=self.path.lstat()
        if ((row.st_dev,row.st_ino)!=self.identity or not stat.S_ISREG(file.st_mode) or file.st_nlink!=1
                or (os.name=='posix' and (file.st_uid!=os.geteuid() or stat.S_IMODE(file.st_mode)!=0o600))):
            raise CapacityError('共享容量账本文件或目录身份已变化。')

    @contextmanager
    def _read(self):
        """Historical proof without acquiring a second host ledger writer."""
        self._checked_file()
        db=sqlite3.connect(self.path.as_uri()+'?mode=ro',uri=True,timeout=3);db.row_factory=sqlite3.Row
        try:
            db.execute('PRAGMA query_only=ON');db.execute('BEGIN');self._metadata(db)
            yield db
        except sqlite3.Error:
            raise CapacityError('无法只读核对共享容量凭据，未改变预留。') from None
        finally:db.close()

    @contextmanager
    def _write(self):
        self._checked_file()
        db=sqlite3.connect(self.path,timeout=10);db.row_factory=sqlite3.Row
        try:
            db.execute('PRAGMA synchronous=FULL');db.execute('BEGIN IMMEDIATE')
            # An already-open object must not outlive another boot/config adoption.
            tables=db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='capacity_metadata'").fetchone()
            if tables:
                metadata=dict(db.execute('SELECT key,value FROM capacity_metadata'))
                if metadata and metadata.get('host_id')!=self.host_id:
                    raise CapacityError('共享容量账本主机身份已变化。')
            yield db
            db.commit()
        except sqlite3.Error:
            db.rollback();raise CapacityError('无法持久保存共享容量预留，未继续存储写入。') from None
        except BaseException:
            db.rollback();raise
        finally:db.close()

    def _metadata(self,db):
        actual=dict(db.execute('SELECT key,value FROM capacity_metadata'))
        if actual!={'host_id':self.host_id,'boot_id':self.boot_id,'headroom_bytes':str(self.headroom_bytes)}:
            raise CapacityError('主机启动身份或容量策略已变化，请重新核对。')

    @staticmethod
    def _plan(registry,budget):
        if not isinstance(budget,dict) or set(budget)!=set(PHASES):
            raise CapacityError('需要完整的安装阶段容量预算。')
        roots={};phases={};total=0
        for phase in PHASES:
            values=budget[phase]
            if not isinstance(values,dict) or len(values)>32:raise CapacityError('阶段容量预算无效。')
            phases[phase]={}
            for target,amount in values.items():
                if (target not in registry.roots or not isinstance(amount,dict) or set(amount)!={'bytes','inodes'}
                        or any(not _number(value) for value in amount.values())):
                    raise CapacityError('容量预算只能引用批准的存储目标。')
                if target not in roots:
                    sample=registry.discover(target)
                    roots[target]={key:getattr(sample,key) for key in ('path','device','inode','mount_id')}
                phases[phase][target]=dict(amount);total+=amount['bytes']+amount['inodes']
        if not total or total>LIMIT:raise CapacityError('容量预算为空或超出限制。')
        return {'instance_id':registry.target_instance,'roots':roots,'phases':phases}

    @staticmethod
    def _remaining(plan,cursor):
        pools={}
        for phase in PHASES[cursor:]:
            for target,amount in plan['phases'][phase].items():
                pool=str(plan['roots'][target]['device'])
                value=pools.setdefault(pool,{'bytes':0,'inodes':0})
                for key in value:value[key]+=amount[key]
        return pools

    def _samples(self,plan,registry):
        free={}
        if plan['instance_id']!=registry.target_instance:raise CapacityError('容量预留不属于当前实例。')
        for target,expected in plan['roots'].items():
            sample=registry.discover(target)
            if (expected!={key:getattr(sample,key) for key in expected}
                    or sample.read_only or not sample.writable_by_agent):
                raise CapacityError('已预留的存储挂载或写入权限发生变化。')
            pool=str(sample.device)
            value=free.setdefault(pool,{'bytes':sample.free_bytes,'inodes':sample.available_inodes})
            value['bytes']=min(value['bytes'],sample.free_bytes)
            value['inodes']=(min(value['inodes'],sample.available_inodes)
                if value['inodes'] is not None and sample.available_inodes is not None else None)
        return free

    def _space(self,db,row,registry):
        free=self._samples(json.loads(row['plan']),registry)
        reserved={}
        for claim in db.execute("SELECT plan,cursor FROM capacity_claim WHERE state='active'"):
            for pool,amount in self._remaining(json.loads(claim['plan']),claim['cursor']).items():
                value=reserved.setdefault(pool,{'bytes':0,'inodes':0})
                for key in value:value[key]+=amount[key]
        for pool,available in free.items():
            demand=reserved.get(pool,{'bytes':0,'inodes':0})
            if demand['bytes']+self.headroom_bytes>available['bytes']:
                raise CapacityError('此磁盘的可用容量已被其他任务预留或不足，未继续。')
            if demand['inodes'] and (available['inodes'] is None or demand['inodes']>available['inodes']):
                raise CapacityError('此磁盘的可用文件节点不足或无法核对，未继续。')

    @staticmethod
    def _worker(operation_id,epoch,token):
        if (str(uuid.UUID(operation_id))!=operation_id or type(epoch) is not int or not 1<=epoch<2**63
                or not isinstance(token,str) or not 32<=len(token)<=256):
            raise CapacityError('容量预留执行身份无效。')
        return hashlib.sha256(token.encode()).hexdigest()

    def _owned(self,db,grant):
        self._metadata(db)
        digest=self._worker(grant.operation_id,grant.epoch,grant.token)
        row=db.execute('SELECT * FROM capacity_claim WHERE operation_id=?',(grant.operation_id,)).fetchone()
        if (row is None or row['state']!='active' or row['epoch']!=grant.epoch
                or not secrets.compare_digest(row['token_hash'],digest)):
            raise CapacityError('容量预留已失效，旧任务不能修改或释放。')
        return row

    def reserve(self,registry,operation_id,epoch,token,budget):
        digest=self._worker(operation_id,epoch,token)
        plan=_encoded(self._plan(registry,budget));fingerprint=hashlib.sha256(plan.encode()).hexdigest()
        with self._write() as db:
            self._metadata(db)
            old=db.execute('SELECT * FROM capacity_claim WHERE operation_id=?',(operation_id,)).fetchone()
            if old:
                if (old['fingerprint']!=fingerprint or old['state']!='active' or old['epoch']>epoch
                        or (old['epoch']==epoch and not secrets.compare_digest(old['token_hash'],digest))):
                    raise CapacityError('原容量计划或执行身份不一致，未接管。')
                db.execute('UPDATE capacity_claim SET epoch=?,token_hash=? WHERE operation_id=?',(epoch,digest,operation_id))
            else:
                db.execute('INSERT INTO capacity_claim VALUES (?,?,?,?,?,?,0,\'active\')',
                    (operation_id,registry.target_instance,epoch,digest,plan,fingerprint))
            row=db.execute('SELECT * FROM capacity_claim WHERE operation_id=?',(operation_id,)).fetchone()
            self._space(db,row,registry)
        return CapacityGrant(operation_id,epoch,token)

    def check(self,grant,registry):
        with self._write() as db:self._space(db,self._owned(db,grant),registry)

    def finish_phase(self,grant,registry,phase):
        if phase not in PHASES:raise CapacityError('容量核对阶段无效。')
        with self._write() as db:
            row=self._owned(db,grant);index=PHASES.index(phase)
            if index>row['cursor']:raise CapacityError('不能提前释放尚未完成阶段的容量。')
            if index==row['cursor']:
                db.execute('UPDATE capacity_claim SET cursor=cursor+1 WHERE operation_id=?',(grant.operation_id,))
                row=db.execute('SELECT * FROM capacity_claim WHERE operation_id=?',(grant.operation_id,)).fetchone()
            self._space(db,row,registry)

    def release(self,grant):
        with self._write() as db:
            row=self._owned(db,grant)
            if row['cursor']!=len(PHASES):raise CapacityError('原任务尚未核对完成，预留不会自动释放。')
            db.execute("UPDATE capacity_claim SET state='finished' WHERE operation_id=?",(grant.operation_id,))

    def complete(self,grant,registry,*,check_current=None):
        """Trusted executor's verified all-work completion, in one transaction.

        Completed writes are already reflected in physical free space; do not
        require enough space to perform them a second time. Still validate the
        original worker, host/boot/policy, instance and every selected mount.
        """
        if check_current is not None and not callable(check_current):raise CapacityError('容量结束授权检查无效。')
        if check_current is not None:check_current()
        with self._write() as db:
            row=self._owned(db,grant)
            self._samples(json.loads(row['plan']),registry)
            if check_current is not None:check_current()
            db.execute("UPDATE capacity_claim SET cursor=?,state='finished' WHERE operation_id=?",
                       (len(PHASES),grant.operation_id))

    def completed(self,operation_id,instance_id,*,epoch):
        """Bounded historical receipt, never an admission or permission to write."""
        if (not isinstance(operation_id,str) or str(uuid.UUID(operation_id))!=operation_id
                or not isinstance(instance_id,str) or type(epoch) is not int or epoch<1):
            raise CapacityError('容量完成凭据的任务、实例或代次无效。')
        with self._write() as db:
            self._metadata(db)
            row=db.execute('SELECT * FROM capacity_claim WHERE operation_id=?',[operation_id]).fetchone()
            if row is None:return False
            if not secrets.compare_digest(hashlib.sha256(row['plan'].encode()).hexdigest(),row['fingerprint']):
                raise CapacityError('原容量计划凭据已变化。')
            return (row['instance_id']==instance_id and row['epoch']==epoch
                    and row['state']=='finished' and row['cursor']==len(PHASES))

    def complete_verified(self,registry,operation_id,epoch,budget,*,check_current):
        """Trusted executor's readback of ACTUALLY finished original work.

        The caller must verify original child/journal/data under its current
        maintenance permit. This neither adopts a new worker nor admits writes.
        Keep the original execution epoch; written bytes are already in free.
        """
        if (not callable(check_current) or not isinstance(operation_id,str) or str(uuid.UUID(operation_id))!=operation_id
                or type(epoch) is not int or epoch<1):
            raise CapacityError('原已完成任务的容量核对身份无效。')
        check_current();plan=_encoded(self._plan(registry,budget));fingerprint=hashlib.sha256(plan.encode()).hexdigest()
        with self._write() as db:
            self._metadata(db)
            row=db.execute('SELECT * FROM capacity_claim WHERE operation_id=?',[operation_id]).fetchone()
            if (row is None or row['instance_id']!=registry.target_instance or row['epoch']!=epoch
                    or row['plan']!=plan or not secrets.compare_digest(row['fingerprint'],fingerprint)):
                raise CapacityError('原完成任务的容量计划、实例或执行代次已变化。')
            self._samples(json.loads(row['plan']),registry);check_current()
            db.execute("UPDATE capacity_claim SET cursor=?,state='finished' WHERE operation_id=?",
                       [len(PHASES),operation_id])

    def summary(self):
        with self._write() as db:
            actual=dict(db.execute('SELECT key,value FROM capacity_metadata'))
            expected={'host_id':self.host_id,'boot_id':self.boot_id,'headroom_bytes':str(self.headroom_bytes)}
            totals={'reserved_bytes':0,'reserved_inodes':0,'active_operations':0}
            for row in db.execute("SELECT plan,cursor FROM capacity_claim WHERE state='active'"):
                totals['active_operations']+=1
                for value in self._remaining(json.loads(row['plan']),row['cursor']).values():
                    totals['reserved_bytes']+=value['bytes'];totals['reserved_inodes']+=value['inodes']
            if actual!=expected:totals['reconciliation_required']=True
            return totals
