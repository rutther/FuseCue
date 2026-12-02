"""Approved local control targets, independent from conversation business APIs."""
from dataclasses import dataclass
import json
import math
import re
import uuid
from django.conf import settings
from django.views.decorators.debug import sensitive_variables
from pluginhost.deployment_protocol import Client, AgentUnavailable, AgentRejected, restore_reference
from pluginhost.service_connections.transport import Endpoint


class InstallationUnavailable(ValueError):
    pass


class InstallationConflict(ValueError):
    pass


@dataclass(frozen=True)
class Target:
    key: str
    label: str
    socket: str
    server_uid: int
    instance_id: str


def _key(value):
    return isinstance(value,str) and re.fullmatch('[A-Za-z0-9_-]{1,64}',value)


def _targets(values):
    if not isinstance(values,dict) or len(values)>32:
        raise ValueError('服务安装代理配置无效。')
    result=[]
    for key,row in values.items():
        if (not _key(key) or not isinstance(row,dict)
                or set(row)!={'label','socket','server_uid','instance_id'}
                or not isinstance(row['label'],str) or not 1<=len(row['label'])<=120
                or not isinstance(row['instance_id'],str)
                or not re.fullmatch('[A-Za-z0-9_.-]{1,120}',row['instance_id'])):
            raise ValueError('服务安装代理配置无效。')
        # Reuse the exact transport constructor validation; no connection made.
        Client(row['socket'],server_uid=row['server_uid'])
        result.append(Target(key=key,**row))
    return tuple(result)


def deployment_config(environ):
    raw=environ.get('SITEOS_SERVICE_INSTALL_AGENTS_JSON','{}')
    try:
        if len(raw)>65536:
            raise ValueError()
        values=json.loads(raw)
        _targets(values)
    except (ValueError,TypeError,KeyError,RecursionError):
        raise ValueError('服务安装代理部署配置无效。') from None
    return {'SITEOS_SERVICE_INSTALL_AGENTS':values}


def configured_targets():
    return _targets(getattr(settings,'SITEOS_SERVICE_INSTALL_AGENTS',{}))


def target(key):
    return next((row for row in configured_targets() if row.key==key),None) or _missing()


def _missing():
    raise ValueError('目标服务器未在部署配置中授权。')


class ControlClient:
    def __init__(self,target):
        self.target=target
        self.client=Client(target.socket,server_uid=target.server_uid)

    @sensitive_variables()
    def _call(self,method,values):
        try:
            return self.client.call(method,values)
        except AgentRejected as error:
            if error.code=='conflict':
                raise InstallationConflict('安装请求冲突或任务不存在。') from None
            raise ValueError('安装计划被代理拒绝，请重新核对。') from None
        except AgentUnavailable:
            raise InstallationUnavailable('目标安装代理暂不可达或身份核对失败，任务未被标记成功。') from None

    def catalog(self):
        data=self._call('catalog',{})
        try:
            if (not isinstance(data,dict) or data.get('instance_id')!=self.target.instance_id
                    or type(data.get('control_protocol')) is not int or data['control_protocol']!=1
                    or not isinstance(data.get('roots'),dict) or not 1<=len(data['roots'])<=32
                    or not isinstance(data.get('releases'),list) or len(data['releases'])>32
                    or not isinstance(data.get('connections'),dict) or len(data['connections'])>32):
                raise ValueError()
            for key,path in data['roots'].items():
                if not _key(key) or not isinstance(path,str) or not path.startswith('/') or len(path)>4096:
                    raise ValueError()
            releases=[]
            for row in data['releases']:
                if (not isinstance(row,dict) or not re.fullmatch('[a-f0-9]{64}',row['digest'])
                        or not isinstance(row['version'],str) or not 1<=len(row['version'])<=80
                        or type(row['required_bytes']) is not int or row['required_bytes']<=0
                        or not isinstance(row['root'],str) or not row['root'].startswith('/')):
                    raise ValueError()
                releases.append({key:row[key] for key in ('digest','version','root','required_bytes')})
            connections={}
            for key,row in data['connections'].items():
                if (not _key(key) or not isinstance(row,dict) or row.get('kind') not in ('managed','external','provisioned')
                        or not isinstance(row.get('label'),str) or not 1<=len(row['label'])<=120):
                    raise ValueError()
                public=row.get('public_url','')
                if public:
                    public=Endpoint(public,allow_loopback_http=True).origin+'/'
                connections[key]={'kind':row['kind'],'label':row['label'],'public_url':public}
            completed=data.get('completed_installation')
            if completed is not None:
                if (not isinstance(completed,dict) or completed.get('status')!='succeeded'
                        or not isinstance(completed.get('plan'),dict)):
                    raise ValueError()
                plan=completed['plan'];storage=plan.get('storage')
                if (plan.get('instance_id')!=self.target.instance_id
                        or not isinstance(plan.get('release_digest'),str)
                        or not re.fullmatch('[a-f0-9]{64}',plan['release_digest'])
                        or not isinstance(storage,dict) or not storage
                        or set(storage)-{'program','database','media','temporary','backup'}
                        or any(not isinstance(key,str) or key not in data['roots'] for key in storage.values())):
                    raise ValueError()
                completed={'id':str(uuid.UUID(str(completed['id']))),'status':'succeeded',
                    'plan':{key:plan[key] for key in ('instance_id','release_digest','storage')},
                    **({'application_origin':data['completed_installation']['application_origin']} if data['completed_installation'].get('application_origin') is not None else {})}
                if 'application_origin' in completed:
                    from pluginhost.deployment_protocol import installation_origin
                    completed['application_origin']=installation_origin(completed['application_origin'],completed['id'])
            feature=data.get('recovery_control')
            if feature is not None:
                if (not isinstance(feature,dict) or type(feature.get('protocol')) is not int
                        or type(feature.get('asynchronous')) is not bool):
                    raise ValueError()
                feature={key:feature[key] for key in ('protocol','asynchronous')}
            active=data.get('active_installation')
            if active is not None:
                plan=active.get('plan') if isinstance(active,dict) else None
                storage=plan.get('storage') if isinstance(plan,dict) else None
                if (not isinstance(active,dict) or active.get('status') not in ('queued','running','needs_recovery')
                        or active.get('phase') not in ('queued','preflight','provision','migrate','initialize','health')
                        or type(active.get('epoch')) is not int or active['epoch']<0
                        or not isinstance(plan,dict) or plan.get('instance_id')!=self.target.instance_id
                        or not isinstance(plan.get('release_digest'),str)
                        or not re.fullmatch('[a-f0-9]{64}',plan['release_digest'])
                        or not isinstance(storage,dict) or not storage
                        or set(storage)-{'program','database','media','temporary','backup'}
                        or any(not isinstance(key,str) or key not in data['roots'] for key in storage.values())):
                    raise ValueError()
                active={'id':_uuid(active['id']),'status':active['status'],'phase':active['phase'],
                    'epoch':active['epoch'],'plan':{key:plan[key] for key in ('instance_id','release_digest','storage')}}
            backup=data.get('backup_control')
            if backup is not None:
                if (not isinstance(backup,dict) or type(backup.get('protocol')) is not int
                        or type(backup.get('asynchronous')) is not bool or type(backup.get('configured')) is not bool
                        or not isinstance(backup.get('actions'),list) or len(backup['actions'])>2
                        or any(action not in ('create','resume-created') for action in backup['actions'])):
                    raise ValueError()
                backup={key:backup[key] for key in ('protocol','asynchronous','configured','actions')}
            restore=data.get('restore_control')
            if restore is not None:
                if (not isinstance(restore,dict) or type(restore.get('protocol')) is not int
                        or type(restore.get('asynchronous')) is not bool or type(restore.get('configured')) is not bool
                        or type(restore.get('execution_ready')) is not bool or not isinstance(restore.get('actions'),list)
                        or len(restore['actions'])>4 or any(action not in ('create','reconcile-original','activate-local','reconcile-activation') for action in restore['actions'])):raise ValueError()
                reference=restore_reference(restore.get('reference'))
                restore={key:restore[key] for key in ('protocol','asynchronous','configured','execution_ready','actions')}
                if reference is not None:restore['reference']=reference
            upgrade=data.get('application_upgrade_review_control')
            if upgrade is not None:
                if (not isinstance(upgrade,dict) or type(upgrade.get('protocol')) is not int
                        or type(upgrade.get('asynchronous')) is not bool or type(upgrade.get('configured')) is not bool):
                    raise ValueError()
                upgrade={key:upgrade[key] for key in ('protocol','asynchronous','configured')}
            upgrade_recovery=data.get('application_upgrade_recovery_control')
            if upgrade_recovery is not None:
                if (not isinstance(upgrade_recovery,dict) or type(upgrade_recovery.get('protocol')) is not int
                        or type(upgrade_recovery.get('asynchronous')) is not bool
                        or type(upgrade_recovery.get('configured')) is not bool):raise ValueError()
                upgrade_recovery={key:upgrade_recovery[key] for key in ('protocol','asynchronous','configured')}
            upgrade_retry=data.get('application_upgrade_retry_control')
            if upgrade_retry is not None:
                if (not isinstance(upgrade_retry,dict) or type(upgrade_retry.get('protocol')) is not int
                        or any(type(upgrade_retry.get(k)) is not bool for k in ('asynchronous','configured'))):
                    raise ValueError()
                upgrade_retry={k:upgrade_retry[k] for k in ('protocol','asynchronous','configured')}
            compensation={}
            for key in ('application_compensation_control','application_compensation_cleanup_control','application_upgrade_cleanup_control'):
                value=data.get(key)
                if value is not None:
                    if (not isinstance(value,dict) or type(value.get('protocol')) is not int
                            or any(type(value.get(k)) is not bool for k in ('asynchronous','configured','execution_ready'))):
                        raise ValueError()
                    value={k:value[k] for k in ('protocol','asynchronous','configured','execution_ready')}
                compensation[key]=value
            return {'control_protocol':1,'instance_id':data['instance_id'],'roots':data['roots'],
                    'releases':releases,'connections':connections,
                    'completed_installation':completed,'recovery_control':feature,'active_installation':active,'backup_control':backup,
                    'restore_control':restore,'application_upgrade_review_control':upgrade,
                    'application_upgrade_recovery_control':upgrade_recovery,
                    'application_upgrade_retry_control':upgrade_retry,**compensation}
        except (ValueError,TypeError,KeyError):
            raise InstallationUnavailable('目标安装代理的实例、协议或目录元数据不匹配。') from None

    def inventory(self):
        catalog=self.catalog()
        rows=self._call('inventory',{})
        fields=('target_instance','target_id','path','device','inode','mount_id','total_bytes',
                'free_bytes','available_inodes','read_only','writable_by_agent','sampled_at')
        try:
            if not isinstance(rows,list) or not 1<=len(rows)<=32:
                raise ValueError()
            result=[]
            seen=set()
            for row in rows:
                if (not isinstance(row,dict) or row.get('target_instance')!=self.target.instance_id
                        or not _key(row['target_id']) or row['target_id'] in seen
                        or catalog['roots'].get(row['target_id'])!=row['path']
                        or any(type(row[key]) is not int or row[key]<0
                               for key in ('device','total_bytes','free_bytes'))
                        or type(row['inode']) is not int or row['inode']<=0
                        or row['free_bytes']>row['total_bytes']
                        or not isinstance(row['mount_id'],str) or len(row['mount_id'])>128
                        or (row['available_inodes'] is not None and
                            (type(row['available_inodes']) is not int or row['available_inodes']<0))
                        or (row['read_only'] is not None and type(row['read_only']) is not bool)
                        or type(row['writable_by_agent']) is not bool
                        or type(row['sampled_at']) not in (int,float)
                        or not math.isfinite(row['sampled_at']) or row['sampled_at']<=0):
                    raise ValueError()
                seen.add(row['target_id'])
                result.append({key:row[key] for key in fields})
            if seen!=set(catalog['roots']):
                raise ValueError()
            return result
        except (ValueError,TypeError,KeyError,OverflowError):
            raise InstallationUnavailable('目标存储清单无效，请刷新检查目标服务器。') from None

    def operation(self,operation_id):
        self.catalog()
        identity=str(uuid.UUID(str(operation_id)))
        return self._call('operation',{'id':identity})

    def request(self,request_key):
        self.catalog()
        return self._call('request',{'request_key':request_key})

    @sensitive_variables()
    def queue(self,request_key,plan,initialization):
        self.catalog()
        return self._call('queue',{'request_key':request_key,'plan':plan,'initialization':initialization})

    def preflight(self,snapshot,required_bytes):
        self.catalog()
        return self._call('preflight',{'snapshot':snapshot,'required_bytes':required_bytes})

    def _recovery_ready(self):
        if self.catalog().get('recovery_control')!={'protocol':1,'asynchronous':True}:
            raise InstallationUnavailable('目标代理尚不支持恢复面板，请先核对部署版本。')

    def recovery_capability(self,operation_id):
        identity=_uuid(operation_id)
        if self.catalog().get('recovery_control')!={'protocol':1,'asynchronous':True}:
            return {'supported':False,'reason':'agent_upgrade_required'}
        data=self._call('recovery_capability',{'operation_id':identity})
        if (not isinstance(data,dict) or data.get('operation_id')!=identity
                or type(data.get('supported')) is not bool or type(data.get('protocol')) is not int
                or data['protocol']!=1 or data.get('asynchronous') is not True
                or data.get('reason') not in ('','original_state_or_signed_capability_unavailable','adapter_unavailable')):
            raise InstallationUnavailable('恢复能力或原任务身份不匹配。')
        return {key:data[key] for key in ('supported','reason')}

    def recovery_review(self,request_key,operation_id,**binding):
        self._recovery_ready();identity=_uuid(operation_id)
        data=self._call('recovery_review',{'request_key':_request_key(request_key),
            'operation_id':identity,**_binding(binding)})
        return _recovery_result(data,identity,kind='review')

    @sensitive_variables()
    def recovery_request(self,request_id,*,operation_id,**binding):
        self._recovery_ready();identity=_uuid(request_id)
        return _recovery_result(self._call('recovery_request',{'id':identity,**_binding(binding)}),
            _uuid(operation_id),request_id=identity)

    @sensitive_variables()
    def recovery_request_key(self,request_key,*,operation_id,**binding):
        self._recovery_ready()
        data=self._call('recovery_request_key',{'request_key':_request_key(request_key),**_binding(binding)})
        return None if data is None else _recovery_result(data,_uuid(operation_id))

    @sensitive_variables()
    def recovery_retry(self,request_id,*,operation_id,**binding):
        # Validate original identity BEFORE an action, not merely its reply.
        self.recovery_request(request_id,operation_id=operation_id,**binding)
        return _recovery_result(self._call('recovery_retry',{'id':_uuid(request_id),**_binding(binding)}),
            _uuid(operation_id),request_id=_uuid(request_id))

    @sensitive_variables()
    def recovery_confirm(self,request_key,review_request_id,*,operation_id,**binding):
        # The browser supplies only the original request ID. The private review
        # ticket is fetched over the authenticated agent transport, never a form.
        original=self.recovery_request(review_request_id,operation_id=operation_id,**binding)
        if original['kind']!='review' or original['status']!='succeeded':
            raise InstallationUnavailable('原核对结果尚未就绪，未提交恢复确认。')
        review=original['result']
        data=self._call('recovery_confirm',{'request_key':_request_key(request_key),'review_id':review['id'],
            'token':review['token'],**_binding(binding)})
        return _recovery_result(data,_uuid(operation_id),kind='confirm')


def _uuid(value):
    try:
        if not isinstance(value,str) or str(uuid.UUID(value))!=value:raise ValueError()
        return value
    except (ValueError,TypeError,AttributeError):
        raise InstallationUnavailable('安装控制记录标识无效。') from None


def _request_key(value):
    if not isinstance(value,str) or not re.fullmatch('[A-Za-z0-9_.:-]{16,160}',value):
        raise InstallationUnavailable('恢复请求标识无效。')
    return value


def _binding(values):
    if set(values)!={'actor_digest','session_digest'} or any(
            not isinstance(value,str) or not re.fullmatch('[a-f0-9]{64}',value) for value in values.values()):
        raise InstallationUnavailable('恢复操作授权绑定无效。')
    return values


def _number(value):
    return type(value) in (int,float) and math.isfinite(value) and value>0


@sensitive_variables()
def _recovery_result(data,operation_id,*,request_id=None,kind=None):
    try:
        if (not isinstance(data,dict) or data.get('operation_id')!=operation_id
                or (request_id is not None and data.get('id')!=request_id)
                or (kind is not None and data.get('kind')!=kind)
                or data.get('kind') not in ('review','confirm')
                or data.get('status') not in ('queued','running','needs_recovery','succeeded','failed')
                or type(data.get('epoch')) is not int or data['epoch']<0
                or data.get('error_code') not in ('','request_expired','review_expired','recovery_requires_check')
                or not _number(data.get('created_at')) or not _number(data.get('updated_at'))):raise ValueError()
        identity=_uuid(data['id']);result=data.get('result')
        if data['status']!='succeeded':
            if result is not None:raise ValueError()
        elif not isinstance(result,dict) or result.get('operation_id')!=operation_id:raise ValueError()
        elif data['kind']=='review':
            summary=result.get('summary')
            if (type(result.get('epoch')) is not int or result['epoch']<0 or not _number(result.get('expires_at'))
                    or not isinstance(result.get('token'),str) or not 16<=len(result['token'])<=1024
                    or not isinstance(summary,dict) or type(summary.get('migrations_complete')) is not bool
                    or summary.get('initialization') not in ('initialized','not_initialized')):raise ValueError()
            result={key:result[key] for key in ('operation_id','epoch','expires_at','token')}
            result.update(id=_uuid(data['result']['id']),summary={key:summary[key] for key in ('migrations_complete','initialization')})
        else:
            if result.get('state') not in ('queued','closed') or type(result.get('newly_queued')) is not bool:raise ValueError()
            result={'operation_id':operation_id,'receipt':_uuid(result['receipt']),
                'state':result['state'],'newly_queued':result['newly_queued']}
        return {'id':identity,'operation_id':operation_id,'result':result,
            **{key:data[key] for key in ('kind','status','epoch','error_code','created_at','updated_at')}}
    except (ValueError,TypeError,KeyError,OverflowError):
        raise InstallationUnavailable('原恢复请求的身份或结果格式无法核对。') from None
