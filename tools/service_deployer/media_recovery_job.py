"""Owned one-off recovery DB job: fixed old image, read-only helper and media.

The Root CLI persists intent before create and CID before start. observe() never
starts, retries, deletes, or stops anything. A control timeout retains the exact
job; the caller must observe that job, not infer an outcome from elapsed time.
"""
import hashlib,json,os,re,stat,uuid
from pathlib import Path
from .docker_control import DockerControl
from .docker_service import DockerService
from .media_recovery_payload import encoded,read_json,receipt,request_digest
from .recovery_resources import _container_state,_environment,_isolated
from .storage import _checked_directory


def _directory(path,uid):
    _checked_directory(path)
    row=path.stat()
    # Root's existing control directories inherit the systemd agent's dedicated
    # primary group. Mode 0700 still grants access only to Root; do not chown an
    # authenticated original directory merely to normalize its irrelevant gid.
    # The runtime-owned output directory keeps its exact 10001:10001 contract.
    if os.name=='posix' and (row.st_uid!=uid or uid!=0 and row.st_gid!=uid or stat.S_IMODE(row.st_mode)!=0o700):
        raise ValueError('private_media_job_directory_changed')
    # Retain gid/mode in the live identity, rejecting any later replacement or
    # ownership change before create/start/result observation.
    return row.st_dev,row.st_ino,row.st_uid,row.st_gid,stat.S_IMODE(row.st_mode)


def _mkdir(path,uid):
    try:path.mkdir(mode=0o700)
    except FileExistsError:pass
    else:
        if os.name=='posix':os.chown(path,uid,uid)
    return _directory(path,uid)


def _file(path,*,uid,mode,digest,limit=2*1024*1024):
    _checked_directory(path.parent)
    fd=os.open(path,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0))
    with os.fdopen(fd,'rb') as stream:
        row=os.fstat(stream.fileno());body=stream.read(limit+1)
    if (not stat.S_ISREG(row.st_mode) or row.st_nlink!=1 or len(body)>limit
            or os.name=='posix' and (row.st_uid!=uid or row.st_gid!=uid or stat.S_IMODE(row.st_mode) not in mode)
            or hashlib.sha256(body).hexdigest()!=digest):raise ValueError('private_media_job_file_changed')
    return row.st_dev,row.st_ino


def _environment_bytes(values):
    if (not isinstance(values,dict) or any(not isinstance(k,str) or re.fullmatch('CONVERSATIONS_[A-Z0-9_]+',k) is None
            or not isinstance(v,str) or any(c in v for c in '\r\n\0') for k,v in values.items())):
        raise ValueError('invalid_original_media_job_environment')
    body=''.join(k+'='+v+'\n' for k,v in sorted(values.items())).encode()
    if len(body)>32768:raise ValueError('invalid_original_media_job_environment')
    return body


class MediaRecoveryJob(DockerControl):
    error_type=ValueError

    def __init__(self,service,bundle,hashes,request,attempt):
        if (not isinstance(service,DockerService) or service.image_contract is None or service.media_root is None
                or type(attempt) is not int or not 1<=attempt<=64
                or not isinstance(hashes,dict) or set(hashes)!={'worker.py','database.py'}
                or any(not isinstance(v,str) or re.fullmatch('[a-f0-9]{64}',v) is None for v in hashes.values())):
            raise ValueError('invalid_fixed_media_job')
        self.service,self.runner=service,service.runner
        self.request=json.loads(encoded(request));self.digest=request_digest(self.request)
        if self.request['instance_id']!=service.instance_id:raise ValueError('original_media_job_instance_changed')
        self.bundle=_checked_directory(Path(bundle));self.hashes=dict(hashes)
        self.helper_digest=hashlib.sha256(encoded(hashes)).hexdigest()
        operation=self.request['operation'];action=self.request['action']
        suffix=hashlib.sha256(encoded([operation,action,attempt])).hexdigest()[:24]
        self.name='siteos-cv-media-'+suffix
        self.labels={**service.labels,'siteos.conversations.media-operation':operation,
            'siteos.conversations.media-action':action,'siteos.conversations.media-attempt':str(attempt),
            'siteos.conversations.media-request':self.digest,'siteos.conversations.media-helper':self.helper_digest}
        self.parents=[service.root/'media-recovery',service.root/'media-recovery'/operation]
        self.directory=self.parents[-1]/(action+'-'+str(attempt))
        self.request_path=self.directory/'request.json';self.output=self.directory/'result';self.result_path=self.output/'result.json'
        self.mounts=[(self.bundle/'worker.py','/run/siteos-recovery/worker.py',False),
            (self.bundle/'database.py','/run/siteos-recovery/database.py',False),
            (self.request_path,'/run/siteos-recovery/request.json',False),
            (self.output,'/run/siteos-recovery/result',True),
            (service.media_root,'/var/lib/conversations/media',False)]
        if any(not p.is_absolute() or any(c in str(p) for c in '\0\r\n,') for p,_,_ in self.mounts):
            raise ValueError('invalid_fixed_media_job_path')
        self.identities=None

    def prepare(self):
        _directory(self.service.root,0)
        for path in [*self.parents,self.directory]:_mkdir(path,0)
        _mkdir(self.output,10001)
        try:fd=os.open(self.request_path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,'O_NOFOLLOW',0),0o600)
        except FileExistsError:pass
        else:
            with os.fdopen(fd,'wb') as stream:
                stream.write(encoded(self.request));stream.flush();os.fsync(stream.fileno())
                if os.name=='posix':os.fchown(stream.fileno(),10001,10001);os.fchmod(stream.fileno(),0o400)
            if os.name!='posix':self.request_path.chmod(0o400)
        current=self._storage()
        if self.identities is not None and current!=self.identities:raise ValueError('original_media_job_storage_changed')
        self.identities=current

    def open_existing(self):
        """Authenticate retained control files without creating replacements."""
        self.identities=self._storage()

    def _storage(self):
        value={str(p):_directory(p,uid) for p,uid in [(self.service.root,0),*[(p,0) for p in self.parents],
            (self.directory,0),(self.output,10001)]}
        value['request']=_file(self.request_path,uid=10001,mode=(0o400,),digest=self.digest,limit=16*1024*1024)
        for name in self.hashes:value[name]=_file(self.bundle/name,uid=0,mode=(0o400,0o444,0o644),digest=self.hashes[name])
        row=_checked_directory(self.service.media_root).stat();value['media']=(row.st_dev,row.st_ino)
        return value

    def _storage_check(self):
        if self.identities is None or self._storage()!=self.identities:raise ValueError('original_media_job_storage_changed')

    def _environment_body(self,environment):
        body=_environment_bytes(environment)
        if (environment.get('CONVERSATIONS_INSTANCE_ID')!=self.request['instance_id']
                or environment.get('CONVERSATIONS_RELEASE_DIGEST')!=self.service.release.digest):
            raise ValueError('original_media_job_environment_identity_changed')
        return body

    def inspected(self,environment,identity=None):
        self._storage_check();self._environment_body(environment)
        row=self._inspect(self.name)
        if row is None:raise ValueError('original_media_job_missing')
        state=_container_state(row);config=row.get('Config',{});host=row.get('HostConfig',{})
        if (identity is not None and row['Id']!=identity or row.get('Name')!='/'+self.name
                or row.get('Image')!=self.service.image or config.get('Labels')!=self.labels
                or config.get('Entrypoint')!=[self.service.python]
                or config.get('Cmd')!=['-B','/run/siteos-recovery/worker.py']
                or not self.service._network_matches(host.get('NetworkMode'))
                or host.get('PortBindings') not in (None,{})
                or host.get('LogConfig',{}).get('Type')!='none'
                or host.get('RestartPolicy',{}).get('Name') not in ('','no')
                or row.get('RestartCount',0)!=0):raise ValueError('original_media_job_contract_changed')
        _isolated(row,'10001:10001');_environment(row,environment)
        if self.service.network_id is not None:
            networks=row.get('NetworkSettings',{}).get('Networks',{})
            allowed=('',self.service.network_id) if state['status']=='created' else (self.service.network_id,)
            if set(networks)!={self.service.network} or networks[self.service.network].get('NetworkID') not in allowed:
                raise ValueError('original_media_job_network_changed')
        seen=[]
        for mount in row.get('Mounts',[]):
            if mount.get('Type')=='tmpfs' and mount.get('Destination')=='/tmp':continue
            seen.append((mount.get('Type'),mount.get('Source'),mount.get('Destination'),mount.get('RW')))
        expected={('bind',str(p),target,writable) for p,target,writable in self.mounts}
        if len(seen)!=len(expected) or set(seen)!=expected:raise ValueError('original_media_job_mounts_changed')
        return row

    def create(self,environment,*,on_created):
        if not callable(on_created):raise ValueError('durable_media_job_cid_callback_required')
        self._storage_check();body=self._environment_body(environment)
        service=self.service;service.release.revalidate();service._validate_image();service._validate_network()
        if self._inspect(self.name) is not None:raise ValueError('observe_original_media_job_before_retry')
        args=['create','--name',self.name,'--pull','never','--read-only','--log-driver','none',
            '--cap-drop','ALL','--security-opt','no-new-privileges','--user','10001:10001',
            '--memory','384m','--memory-swap','384m','--cpus','0.75','--pids-limit','128',
            '--tmpfs','/tmp:rw,size=32m,mode=1777','--network',service.network,
            '--workdir','/srv/conversations','--env-file','/dev/stdin',
            '-e','PYTHONDONTWRITEBYTECODE=1','-e','PYTHONPATH=/srv/conversations',
            '-e','DJANGO_SETTINGS_MODULE=service.settings']
        for key,value in sorted(self.labels.items()):args+=['--label',key+'='+value]
        for path,target,writable in self.mounts:
            args+=['--mount','type=bind,src='+str(path)+',dst='+target+('' if writable else ',readonly')]
        args+=['--entrypoint',service.python,service.image,'-B','/run/siteos-recovery/worker.py']
        result=self._run(args,input=body);identity=result.stdout.decode('ascii').strip()
        if re.fullmatch('[a-f0-9]{64}',identity) is None:raise ValueError('original_media_job_create_unconfirmed')
        self.inspected(environment,identity);on_created(identity)
        return identity

    def start(self,environment,identity):
        self.service.release.revalidate();self.service._validate_network();self.service._validate_image()
        row=self.inspected(environment,identity)
        if (row['State']['Status']!='created' or row['State'].get('StartedAt')!='0001-01-01T00:00:00Z'):
            raise ValueError('original_media_job_already_started')
        self._run(['start',identity])

    def observe(self,environment,identity):
        row=self.inspected(environment,identity);state=_container_state(row)
        if state['status']=='created':return {'state':'created','container_id':identity}
        if state['status'] in ('running','paused','restarting','removing'):
            return {'state':'running','container_id':identity}
        if state['status'] not in ('exited','dead'):raise ValueError('original_media_job_state_unconfirmed')
        if state['exit_code']!=0 or row['State'].get('OOMKilled') is True:
            return {'state':'failed','container_id':identity,'exit_code':state['exit_code']}
        path=self.result_path
        try:
            if os.name=='posix':
                sample=path.lstat()
                if (sample.st_uid,sample.st_gid)!=(10001,10001):raise ValueError('original_media_job_result_owner_changed')
            result=receipt(self.request,path)
        except OSError:raise ValueError('original_media_job_result_unconfirmed') from None
        return {'state':'succeeded','container_id':identity,'receipt':result}

    def terminal_snapshot(self,environment,identity):
        row=self.inspected(environment,identity);state=_container_state(row)
        if state['status'] not in ('exited','dead'):
            raise ValueError('original_media_job_not_terminal')
        return {'container_id':identity,'status':state['status'],'exit_code':state['exit_code'],
            'oom_killed':row['State'].get('OOMKilled') is True}

    def remove_terminal(self,environment,identity,expected):
        # Caller first durably records this terminal snapshot in the original
        # authenticated recovery. No force, volume deletion, start or retry.
        self._storage_check();self._environment_body(environment)
        if not isinstance(expected,dict) or expected.get('container_id')!=identity:
            raise ValueError('original_media_job_cleanup_identity_changed')
        original=self._inspect(identity)
        if original is None:
            if self._inspect(self.name) is not None:raise ValueError('original_media_job_cleanup_identity_changed')
            return  # An earlier exact rm may have lost its response.
        if self.terminal_snapshot(environment,identity)!=expected:
            raise ValueError('original_media_job_terminal_state_changed')
        self._run(['rm',identity])
        if self._inspect(identity) is not None or self._inspect(self.name) is not None:
            raise ValueError('original_media_job_cleanup_unconfirmed')
