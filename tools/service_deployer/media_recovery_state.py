"""Root-only media recovery checkpoints in the existing maintenance store.

This is not an asynchronous queue or an HTTP authority. The CLI owns AgentLease
and proves the current deployment before every effect. A resumed claim requires
separate host evidence that the previous owner is dead; elapsed time is not proof.
"""
import hashlib,hmac,json,re,secrets
from pathlib import PurePosixPath
from .application_versions import ApplicationVersion,_digest
from .backup_requests import _encoded,_identity
from .backup_state import MaintenanceStore
from .state import InstallConflict,InstallStore

PHASES=('queued','controls_stop_intent','controls_stopped','app_stop_intent','app_stopped',
        'fence_intent','fenced','files_intent','files_done','database_intent',
        'database_done','finish_intent','media_finished','app_start_intent','app_restored',
        'controls_start_intent','controls_restored','complete')
EVIDENCE=frozenset(('fence_job','fence_manifest','stop_receipt','file_results',
    'database_job','database_receipt','finish_job','finish_receipt','helper_cleanup','helper_cleanup_done',
    'start_receipt','control_receipt'))


def _scene(value):
    if not isinstance(value,dict) or set(value)!={'version','head_fingerprint','media','running','started_at','helper_digest','control_units'}:
        raise ValueError('附件恢复只接受原部署现场，不接受连接信息或任意命令。')
    version=ApplicationVersion(**value['version']);media=value['media']
    prefix='siteos-cv-'+hashlib.sha256(version.deployment_id.encode()).hexdigest()[:12]
    if (not _digest(value['head_fingerprint']) or not _digest(value['helper_digest'])
            or type(value['running']) is not bool or not isinstance(value['started_at'],str)
            or not 1<=len(value['started_at'])<=80
            or not isinstance(media,dict) or set(media)!={'path','device','inode','uid','gid','mode'}
            or not isinstance(media['path'],str) or not PurePosixPath(media['path']).is_absolute()
            or media['path'].startswith('//') or '..' in PurePosixPath(media['path']).parts
            or any(c in media['path'] for c in '\0\r\n,')
            or type(media['device']) is not int or media['device']<0
            or not isinstance(media['inode'],str) or re.fullmatch('[1-9][0-9]{0,79}',media['inode']) is None
            or (media['uid'],media['gid'],media['mode'])!=(10001,10001,0o700)
            or not isinstance(value['control_units'],dict)
            or set(value['control_units'])!={prefix+'-agent.service',prefix+'-web.service'}
            or any(type(v) is not bool for v in value['control_units'].values())):
        raise ValueError('原版本、精确媒体卷或原控制单元身份无效。')
    return json.loads(_encoded(value))


def _owner(value):
    if (not isinstance(value,dict) or set(value)!={'boot_id','pid','start_ticks'}
            or type(value['pid']) is not int or value['pid']<=1
            or not isinstance(value['start_ticks'],str) or not value['start_ticks'].isdecimal()
            or int(value['start_ticks'])<1):raise ValueError('需要精确主机启动及进程启动身份。')
    _identity(value['boot_id'])
    return dict(value)


def _evidence(value):
    if not isinstance(value,dict) or set(value)-EVIDENCE:raise ValueError('未知附件恢复凭据。')
    def check(item):
        if isinstance(item,dict):
            for key,child in item.items():
                if not isinstance(key,str) or any(word in key.lower() for word in ('password','secret','token','environment','credential')) or key.lower()=='env':
                    raise ValueError('恢复日志不能保存秘密或完整环境。')
                check(child)
        elif isinstance(item,list):
            for child in item:check(child)
    check(value);encoded=_encoded(value)
    if len(encoded)>16*1024*1024:raise ValueError('附件恢复凭据超过控制预算。')
    return json.loads(encoded)


class MediaRecoveryState:
    def __init__(self,store,key):
        if not isinstance(store,InstallStore) or not isinstance(key,bytes) or not 32<=len(key)<=128:
            raise ValueError('需要同一私有维护账本和部署认证密钥。')
        self.store,self.key,self.maintenance=store,key,MaintenanceStore(store)
        with store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS media_recovery_checkpoint(
                id TEXT PRIMARY KEY,input_doc TEXT NOT NULL,input_auth TEXT NOT NULL,
                state_doc TEXT NOT NULL,state_auth TEXT NOT NULL)''')

    def _mac(self,purpose,document):
        return hmac.digest(self.key,b'media-recovery-'+purpose+b'-v1\0'+document.encode(),'sha256').hex()

    def _load(self,db,identity):
        raw=db.execute('SELECT * FROM media_recovery_checkpoint WHERE id=?',[_identity(identity)]).fetchone()
        row=db.execute('SELECT * FROM maintenance_operation WHERE id=?',[identity]).fetchone()
        if raw is None or row is None:raise InstallConflict('原附件恢复记录不存在。')
        for name,purpose in (('input',b'input'),('state',b'state')):
            if not hmac.compare_digest(raw[name+'_auth'],self._mac(purpose,raw[name+'_doc'])):
                raise InstallConflict('原附件恢复凭据无法认证。')
        original,state=json.loads(raw['input_doc']),json.loads(raw['state_doc'])
        if (original['id']!=identity or original['request_key']!=row['request_key']
                or row['kind']!='media_recovery' or _scene(original['scene'])!=original['scene']
                or json.loads(row['plan'])!={'instance_id':original['scene']['version']['deployment_id'],
                    'request_digest':hashlib.sha256(_encoded(original['scene'])).hexdigest()}
                or tuple(row[k] for k in ('state','phase','epoch','token_hash'))!=tuple(state[k] for k in ('state','phase','epoch','claim_hash'))
                or state['phase'] not in PHASES):
            raise InstallConflict('原附件恢复现场或维护游标已变化。')
        return dict(row),original,state

    def _save(self,db,identity,state):
        document=_encoded(state).decode()
        db.execute('UPDATE media_recovery_checkpoint SET state_doc=?,state_auth=? WHERE id=?',
                   [document,self._mac(b'state',document),identity])

    def create(self,key,scene,*,before_create=None):
        scene=_scene(scene);digest=hashlib.sha256(_encoded(scene)).hexdigest()
        with self.store._write() as db:
            if before_create is not None and not db.execute('SELECT 1 FROM maintenance_operation WHERE request_key=?',[key]).fetchone():
                if not callable(before_create):raise ValueError('需要原部署维护门禁。')
                before_create(db)
            row=self.maintenance._create(db,'media_recovery',key,{'instance_id':scene['version']['deployment_id'],'request_digest':digest})
            previous=db.execute('SELECT 1 FROM media_recovery_checkpoint WHERE id=?',[row['id']]).fetchone()
            if previous:
                _,original,_=self._load(db,row['id'])
                if original['scene']!=scene:raise InstallConflict('原恢复key已绑定其他现场。')
            else:
                if (row['state'],row['phase'],row['epoch'])!=('queued','queued',0):
                    raise InstallConflict('已有维护工作不能补造附件恢复现场。')
                original=_encoded({'id':row['id'],'request_key':key,'scene':scene}).decode()
                state=_encoded({'state':'queued','phase':'queued','epoch':0,'claim_hash':None,'owner':None,'evidence':{},'jobs':[],'error_code':''}).decode()
                db.execute('INSERT INTO media_recovery_checkpoint VALUES(?,?,?,?,?)',
                    [row['id'],original,self._mac(b'input',original),state,self._mac(b'state',state)])
        return self.record(row['id'])

    def record(self,identity):
        with self.store._write() as db:row,original,state=self._load(db,identity)
        return {'id':row['id'],'scene':original['scene'],**{k:state[k] for k in ('state','phase','epoch','owner','evidence','error_code')},'jobs':state.get('jobs',[])}

    def _claim(self,identity,owner,*,epoch=None,owner_dead=None):
        owner=_owner(owner);token=secrets.token_urlsafe(32)
        with self.store._write() as db:
            row,_,state=self._load(db,identity)
            if epoch is None:
                if state['state']!='queued':raise InstallConflict('原恢复不能自动重新执行。')
                state['phase']='controls_stop_intent'
            elif (type(epoch) is not int or epoch!=state['epoch'] or state['state'] not in ('running','needs_recovery')
                    or owner==state['owner'] or not callable(owner_dead) or owner_dead(state['owner']) is not True):
                raise InstallConflict('原恢复所有者仍活跃或原代次没有死亡证明。')
            state.update(state='running',epoch=state['epoch']+1,owner=owner,
                         claim_hash=hashlib.sha256(token.encode()).hexdigest(),error_code='')
            db.execute("UPDATE maintenance_operation SET state='running',phase=?,epoch=?,token_hash=? WHERE id=?",
                       [state['phase'],state['epoch'],state['claim_hash'],identity])
            self._save(db,identity,state)
        return token

    def claim(self,identity,owner):return self._claim(identity,owner)
    def resume(self,identity,epoch,owner,*,owner_dead):return self._claim(identity,owner,epoch=epoch,owner_dead=owner_dead)

    def _authorized(self,db,identity,token):
        row,_,state=self._load(db,identity)
        if state['state']!='running' or not isinstance(token,str) or not hmac.compare_digest(state['claim_hash'] or '',hashlib.sha256(token.encode()).hexdigest()):
            raise InstallConflict('原附件恢复worker已失效。')
        return row,state

    def advance(self,identity,token,phase,evidence=None):
        evidence=_evidence(evidence or {})
        with self.store._write() as db:
            _,state=self._authorized(db,identity,token);index=PHASES.index(state['phase'])
            if phase not in (state['phase'],PHASES[min(index+1,len(PHASES)-1)]):raise InstallConflict('不能跳过原恢复阶段。')
            for key,value in evidence.items():
                if key in state['evidence'] and state['evidence'][key]!=value:raise InstallConflict('不能覆盖原恢复凭据。')
                state['evidence'][key]=value
            _evidence(state['evidence'])
            terminal=phase=='complete'
            self.maintenance._phase(db,identity,token,phase,state='succeeded' if terminal else 'running')
            state.update(phase=phase,state='succeeded' if terminal else 'running')
            if terminal:
                state['claim_hash']=None
                db.execute('UPDATE maintenance_operation SET token_hash=NULL WHERE id=?',[identity])
            self._save(db,identity,state)
        return self.record(identity)

    def block(self,identity,token,code):
        if not isinstance(code,str) or re.fullmatch('[a-z_]{1,64}',code) is None:raise ValueError('无效恢复原因码。')
        with self.store._write() as db:
            _,state=self._authorized(db,identity,token)
            self.maintenance._phase(db,identity,token,state['phase'],state='needs_recovery')
            state.update(state='needs_recovery',error_code=code)
            self._save(db,identity,state)

    def job_event(self,identity,token,action,attempt,step,contract_hash,*,container_id=None):
        """Append create intent/CID/outcome; no replacement of original jobs.

        The caller must inspect the exact previous job before recording failure;
        a timeout never authorizes another attempt. New attempts replay the same
        request and operation only after the old helper is proven terminal.
        """
        phases={'begin':'fence_intent','apply':'database_intent','finish':'finish_intent'}
        if (action not in phases or type(attempt) is not int or not 1<=attempt<=64
                or step not in ('intent','created','finished','failed') or not _digest(contract_hash)
                or (step=='intent' and container_id is not None)
                or (step!='intent' and not _digest(container_id))):raise ValueError('无效的固定维护任务凭据。')
        event={'action':action,'attempt':attempt,'step':step,'contract_hash':contract_hash}
        if container_id is not None:event['container_id']=container_id
        with self.store._write() as db:
            _,state=self._authorized(db,identity,token)
            if state['phase']!=phases[action]:raise InstallConflict('维护任务不属于原恢复阶段。')
            jobs=state.setdefault('jobs',[])
            previous=[item for item in jobs if item['action']==action]
            last=previous[-1] if previous else None
            if last==event:return
            valid=False
            if step=='intent':
                valid=(last is None and attempt==1 or last is not None and last['step']=='failed'
                    and attempt==last['attempt']+1 and contract_hash==last['contract_hash'])
            elif last is not None and (attempt,contract_hash)==(last['attempt'],last['contract_hash']):
                valid=(step=='created' and last['step']=='intent' or step in ('finished','failed')
                    and last['step']=='created' and container_id==last['container_id'])
            if not valid:raise InstallConflict('不能替换原任务、跳过创建凭据或按超时重试。')
            jobs.append(event);self._save(db,identity,state)
