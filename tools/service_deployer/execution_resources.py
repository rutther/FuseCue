"""Durable resource intents bound to a claimed operation; not removal approval.

The deployment lease is checked in the same transaction as every intent and
identity binding. A stale executor cannot write observations for its successor.
Only bounded nonsecret contracts are accepted; environments live in the vault.
"""
import hashlib
import json
import re
import time
import uuid
from .state import InstallConflict

MANAGEMENT_ARGUMENTS={('check','--fail-level','ERROR'),('check_install_target',),
    ('migrate','--noinput'),('initialize_service',),('provision_database',),('install_step',)}


def _encoded(value):return json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False)


class ExecutionResources:
    def __init__(self,store,operation_id,token,epoch):
        if not store.execution_current(operation_id,token,epoch):raise InstallConflict('安装执行身份已失效。')
        self.store,self.operation_id,self.token,self.epoch=store,operation_id,token,epoch
        plan=store.get(operation_id)['plan'];self.plan=plan
        self.instance_id,self.release_digest=plan['instance_id'],plan['release_digest']
        self.suffix=hashlib.sha256(self.instance_id.encode()).hexdigest()[:24]

    def _assert_current(self,db):
        if not self.store._execution_current(db,self.operation_id,self.token,self.epoch):
            raise InstallConflict('旧安装任务不能继续登记或绑定资源。')

    def intent(self,kind,key,spec):
        if not isinstance(key,str) or not re.fullmatch('[A-Za-z0-9_.-]{1,160}',key) or not isinstance(spec,dict):
            raise ValueError('安装资源标识无效。')
        if kind=='container':
            if (set(spec)!={'role','name','image','owner_id','command','action'} or spec['name']!=key
                    or not isinstance(spec['image'],str) or not re.fullmatch('sha256:[a-f0-9]{64}',spec['image'])
                    or not isinstance(spec['owner_id'],str) or not re.fullmatch('[a-f0-9]{64}',spec['owner_id'])
                    or not isinstance(spec['command'],list) or len(spec['command'])>8
                    or any(not isinstance(value,str) or not re.fullmatch('[A-Za-z0-9_./-]{1,100}',value) for value in spec['command'])
                    or spec['action'] not in (None,'bootstrap','migrate','initialize','advance','inspect','observe','review','recover')):
                raise ValueError('安装容器合同包含未知或敏感字段。')
            expected={'postgres':'siteos-cv-pg-'+self.suffix,'service':'siteos-cv-app-'+self.suffix}
            if spec['role']=='management':
                valid=bool(re.fullmatch('siteos-cv-job-[a-f0-9]{24}',key)) and tuple(spec['command']) in MANAGEMENT_ARGUMENTS
            else:valid=spec['role'] in expected and key==expected[spec['role']] and not spec['command'] and spec['action'] is None
            if not valid:raise ValueError('容器名称不属于原安装实例。')
        elif kind=='network':
            if (set(spec)!={'name','owner_id'} or key!='siteos-conversations-'+self.suffix or spec['name']!=key
                    or not isinstance(spec['owner_id'],str) or not re.fullmatch('[a-f0-9]{64}',spec['owner_id'])):
                raise ValueError('网络合同不属于原安装实例。')
        elif kind=='directory':
            if (set(spec)!={'role','target','relative'} or spec['role'] not in ('postgres','media','temporary','control')
                    or spec['target'] not in {*self.plan.get('storage',{}).values(),'control'}
                    or not isinstance(spec['relative'],str) or not re.fullmatch('[A-Za-z0-9_.-]{1,160}',spec['relative'])):
                raise ValueError('目录合同无效。')
        elif kind=='process':
            if (set(spec)!={'role','command','python'} or spec['role'] not in ('management','service')
                    or not re.fullmatch('siteos-cv-process-[a-f0-9]{24}',key)
                    or not isinstance(spec['command'],list) or not 1<=len(spec['command'])<=8
                    or any(not isinstance(value,str) or not re.fullmatch('[A-Za-z0-9_./:-]{1,100}',value) for value in spec['command'])
                    or not isinstance(spec['python'],str) or len(spec['python'])>1024 or any(char in spec['python'] for char in '\r\n\0')):
                raise ValueError('管理进程合同无效。')
            if ((spec['role']=='management' and tuple(spec['command']) not in MANAGEMENT_ARGUMENTS)
                    or (spec['role']=='service' and spec['command']!=['gunicorn'])):
                raise ValueError('台账只接受固定管理入口，不保存任意命令参数。')
        else:raise ValueError('未支持的安装资源类型。')
        body=_encoded({'instance_id':self.instance_id,'release_digest':self.release_digest,**spec})
        if len(body.encode())>8192:raise ValueError('资源合同超出限制。')
        digest=hashlib.sha256(body.encode()).hexdigest()
        with self.store._write() as db:
            self._assert_current(db)
            row=db.execute('SELECT kind,fingerprint FROM execution_resource WHERE operation_id=? AND epoch=? AND resource_key=?',
                           (self.operation_id,self.epoch,key)).fetchone()
            if row:
                if row['kind']!=kind or row['fingerprint']!=digest:raise InstallConflict('同名安装资源合同已变化，未覆盖原记录。')
            else:
                if db.execute('SELECT count(*) FROM execution_resource WHERE operation_id=?',(self.operation_id,)).fetchone()[0]>=512:
                    raise InstallConflict('原安装资源记录超出限制。')
                now=time.time()
                db.execute('INSERT INTO execution_resource VALUES(?,?,?,?,?,?,NULL,?,?)',
                           (self.operation_id,self.epoch,key,kind,body,digest,now,now))
        return ResourceHandle(self,key,kind,digest)


class ResourceHandle:
    def __init__(self,context,key,kind,fingerprint):
        self.context,self.key,self.kind,self.fingerprint=context,key,kind,fingerprint

    def observe(self,value):
        if not isinstance(value,dict):raise ValueError('资源身份无效。')
        if self.kind in ('container','network'):
            valid=set(value)=={'id'} and isinstance(value['id'],str) and bool(re.fullmatch('[a-f0-9]{64}',value['id']))
        elif self.kind=='directory':
            valid=(set(value)=={'device','inode','mount_id'} and type(value['device']) is int and value['device']>=0
                and type(value['inode']) is int and value['inode']>0 and isinstance(value['mount_id'],str) and len(value['mount_id'])<=128)
        else:
            valid=(set(value)=={'pid','start_ticks','boot_id'} and type(value['pid']) is int and value['pid']>0
                and type(value['start_ticks']) is int and value['start_ticks']>0 and str(uuid.UUID(value['boot_id']))==value['boot_id'])
        if not valid:raise ValueError('资源实际身份无法可靠绑定。')
        body=_encoded(value);context=self.context
        with context.store._write() as db:
            context._assert_current(db)
            row=db.execute('SELECT fingerprint,observed FROM execution_resource WHERE operation_id=? AND epoch=? AND resource_key=?',
                           (context.operation_id,context.epoch,self.key)).fetchone()
            if row is None or row['fingerprint']!=self.fingerprint:raise InstallConflict('资源意图不存在或已变化。')
            if row['observed'] is not None and row['observed']!=body:raise InstallConflict('资源实际身份已绑定，不能覆盖为另一资源。')
            db.execute('UPDATE execution_resource SET observed=?,updated_at=? WHERE operation_id=? AND epoch=? AND resource_key=?',
                       (body,time.time(),context.operation_id,context.epoch,self.key))


class InspectionResources(ExecutionResources):
    """Read/advance jobs before claim, bound to one live recovery critical section.

    A DB advance additionally needs its persistent prepared receipt. This
    context cannot register service/PG starts or run migrate/initialize.
    """
    def __init__(self,store,operation,permit,*,receipt=None):
        from .coordinator import OperationPermit
        from .state import _plan
        if not isinstance(permit,OperationPermit):raise InstallConflict('恢复核对缺少部署互斥许可。')
        permit.check(store)
        self.store,self.operation_id,self.epoch=store,operation['id'],operation['epoch']
        self.permit,self.receipt,self.plan=permit,receipt,operation['plan']
        self.plan_body=_plan(self.plan)
        self.instance_id,self.release_digest=self.plan['instance_id'],self.plan['release_digest']
        self.suffix=hashlib.sha256(self.instance_id.encode()).hexdigest()[:24]
        with store._write() as db:self._assert_current(db)

    def _prepared(self,db):
        if self.receipt is None:return None
        row=db.execute('''SELECT e.*,q.operation_id AS review_operation,q.epoch AS review_epoch,
            q.plan_hash,q.private_hash,q.sealed_hash,q.snapshot_hash AS review_snapshot,q.finished_at,q.state AS review_state,
            p.fingerprint AS current_private,p.sealed FROM recovery_execution e JOIN recovery_review q ON q.id=e.review_id
            JOIN private_parameter p ON p.operation_id=e.operation_id WHERE e.receipt=?''',[self.receipt]).fetchone()
        if (row is None or row['state']!='prepared' or row['operation_id']!=self.operation_id
                or row['review_operation']!=self.operation_id or row['root_epoch']!=self.epoch or row['review_epoch']!=self.epoch
                or row['review_state']!='confirmed' or row['finished_at'] is not None
                or row['plan_hash']!=hashlib.sha256(self.plan_body.encode()).hexdigest()
                or row['private_hash']!=row['current_private'] or row['snapshot_hash']!=row['review_snapshot']
                or row['sealed_hash']!=hashlib.sha256(bytes(row['sealed'])).hexdigest()):
            raise InstallConflict('数据库核对缺少属于原任务的有效推进准备记录。')
        return row

    def _assert_current(self,db):
        self.permit.check(self.store)
        row=db.execute('SELECT status,epoch,plan FROM operation WHERE id=?',[self.operation_id]).fetchone()
        if row is None or (row['status'],row['epoch'],row['plan'])!=('needs_recovery',self.epoch,self.plan_body):
            raise InstallConflict('恢复核对的原状态或代次已变化。')
        self._prepared(db)

    def validate_step(self,payload):
        with self.store._write() as db:
            self._assert_current(db);prepared=self._prepared(db)
            if (payload.get('operation_id')!=self.operation_id or payload.get('instance_id')!=self.instance_id
                    or payload.get('release_digest')!=self.release_digest or type(payload.get('epoch')) is not int):
                raise InstallConflict('恢复核对SQL身份不匹配。')
            action=payload.get('action')
            if action=='recover':
                if (prepared is None or payload.get('receipt')!=self.receipt
                        or payload.get('previous_epoch')!=prepared['database_epoch'] or payload['epoch']!=prepared['target_epoch']):
                    raise InstallConflict('恢复推进与原准备回执不匹配。')
            elif action in ('review','inspect','observe'):
                if not (1<=payload['epoch']<=self.epoch or prepared is not None and payload['epoch']==prepared['target_epoch']):
                    raise InstallConflict('只读核对SQL代次不在原范围内。')
            else:raise InstallConflict('核对身份不能执行迁移、初始化或全新准备。')

    def intent(self,kind,key,spec):
        if (kind!='container' or spec.get('role')!='management'
                or not ((spec.get('command')==['install_step'] and spec.get('action') in ('review','inspect','observe','recover'))
                        or (spec.get('command')==['provision_database'] and spec.get('action')=='inspect'))):
            raise InstallConflict('恢复核对仅登记明确的只读或已准备推进任务。')
        return super().intent(kind,key,spec)


def directory_identity(path):
    from .storage import _checked_directory,_mount_id
    _checked_directory(path);row=path.stat()
    return {'device':row.st_dev,'inode':row.st_ino,'mount_id':_mount_id(path)}


def process_identity(pid):
    from pathlib import Path
    body=Path('/proc/'+str(pid)+'/stat').read_text()
    prefix,separator,suffix=body.rpartition(')')
    values=suffix.split()
    if not separator or not prefix.startswith(str(pid)+' (') or len(values)<20:raise ValueError('管理进程身份无法核对。')
    return {'pid':pid,'start_ticks':int(values[19]),'boot_id':str(uuid.UUID(Path('/proc/sys/kernel/random/boot_id').read_text().strip()))}


def intent(context,kind,key,spec):
    return context.intent(kind,key,spec) if context is not None else None


def observed(handle,value):
    if handle is not None:handle.observe(value)
