"""Public stdlib-only upgrade UI peer contract, copied into the main website.

Canonical source: tools/service_deployer/upgrade_ui_protocol.py. Both web
frontends ship these exact bytes; neither imports the other's app or engine.
"""
import datetime
import math
import re
import uuid

LABELS={'queued':'升级已排队','running':'正在处理原升级','needs_recovery':'原升级需要核对',
    'failed':'本次升级未开始','succeeded':'应用版本已更新','not_executed':'已确认原升级未执行',
    'aborted':'未切换准备已结束'}
REVIEW_LABELS={'queued':'核对已排队','running':'正在核对原升级','succeeded':'原升级核对完成',
    'failed':'本次核对未完成','needs_recovery':'核对已中断，需查回原任务'}
RECOVERY_ACTIONS={'inspect-original':('检查原任务现场','检查应用、数据库与备份，不会启动或停止应用。'),
    'continue-original':('继续原升级','按原版本和备份继续，可能短暂停止会话服务；不会重新创建一次升级。')}
RECOVERY_PHASES=('before_stop','quiescent','before_native','after_native','before_start','after_start')


class UpgradePeerError(ValueError):pass


def _uuid(value):
    if not isinstance(value,str) or str(uuid.UUID(value))!=value:raise ValueError()
    return value


def _digest(value):return isinstance(value,str) and re.fullmatch('[a-f0-9]{64}',value) is not None
def _integer(value,minimum=0):return type(value) is int and minimum<=value<2**63
def _time(value):return type(value) in (int,float) and math.isfinite(value) and value>0


def _result(data,identity,head,status,target):
    if status in ('not_executed','aborted'):
        if (not isinstance(data,dict) or set(data)!={'id','status','head_fingerprint','guard'}
                or data['id']!=identity or data['status']!=status or data['head_fingerprint']!=head):raise ValueError()
        guard=data['guard']
        if (not isinstance(guard,dict) or set(guard)!={'head_fingerprint','maintenance_id','maintenance_epoch'}
                or guard['head_fingerprint']!=head or not _integer(guard['maintenance_epoch'],1)):raise ValueError()
        if guard['maintenance_id'] is not None:_uuid(guard['maintenance_id'])
    elif status=='succeeded':
        if (not isinstance(data,dict) or set(data)!={'head_fingerprint','container_id','release_digest','pg_epoch','root_epoch'}
                or not _digest(data['head_fingerprint']) or not _digest(data['container_id'])
                or data['release_digest']!=target or not _integer(data['pg_epoch'],1) or not _integer(data['root_epoch'],1)):
            raise ValueError()
    elif data is not None:raise ValueError()
    return data


def _attempt_lineage(value,identity):
    fields={'operation_id','previous_attempt_id','attempt_number'}
    if not fields.intersection(value):return {'operation_id':identity,'previous_attempt_id':None,'attempt_number':1}
    if not fields.issubset(value):raise ValueError()
    operation=_uuid(value['operation_id']);previous=value['previous_attempt_id'];number=value['attempt_number']
    if not _integer(number,1) or number>64:raise ValueError()
    if number==1:
        if operation!=identity or previous is not None:raise ValueError()
    elif (_uuid(previous)==identity or operation==identity or (number==2)!=(previous==operation)):
        raise ValueError()
    return {key:value[key] for key in fields}


def upgrade_record(value,deployment):
    try:
        if (not isinstance(value,dict) or value.get('deployment_id')!=deployment or value.get('status') not in LABELS
                or not _digest(value.get('target_release')) or not _digest(value.get('expected_head'))
                or value.get('mode') not in ('upgrade','rollback') or not _integer(value.get('epoch'))
                or (value.get('root_epoch') is not None and not _integer(value['root_epoch'],1))
                or not all(_time(value.get(k)) for k in ('created_at','updated_at'))
                or type(value.get('origin_current_session',False)) is not bool
                or type(value.get('maintenance_pending',False)) is not bool
                or (value.get('maintenance_pending',False) and value['status']!='succeeded')):raise ValueError()
        identity=_uuid(value['id'])
        if value['mode']=='rollback':_uuid(value['reverts'])
        elif value.get('reverts') is not None:raise ValueError()
        result=_result(value.get('result'),identity,value['expected_head'],value['status'],value['target_release'])
        row={k:value[k] for k in ('deployment_id','target_release','expected_head','mode','status','epoch','root_epoch','created_at','updated_at')}
        row.update(id=identity,reverts=value.get('reverts'),result=result,label=LABELS[value['status']],
            kind_label='兼容回退' if value['mode']=='rollback' else '应用升级',
            maintenance_pending=value.get('maintenance_pending',False),
            origin_current_session=value.get('origin_current_session',False),
            created_label=datetime.datetime.fromtimestamp(value['created_at'],datetime.timezone.utc).strftime('%Y-%m-%d %H:%M UTC'))
        if row['maintenance_pending']:row['label']='应用已更新，维护待完成'
        return row|_attempt_lineage(value,identity)
    except (ValueError,KeyError,TypeError,OverflowError,OSError):
        raise UpgradePeerError('原升级记录的范围、状态或完成凭据不匹配，请刷新原记录。') from None


def review_record(value,parent):
    try:
        if (not isinstance(value,dict) or value.get('upgrade_id')!=parent['id'] or value.get('deployment_id')!=parent['deployment_id']
                or value.get('status') not in REVIEW_LABELS or not _integer(value.get('epoch'))
                or not _integer(value.get('expected_epoch'),1) or type(value.get('origin_current_session')) is not bool
                or not all(_time(value.get(k)) for k in ('created_at','updated_at','expires_at'))):raise ValueError()
        identity=_uuid(value['id']);result=value.get('result')
        if value['status']=='succeeded':
            if parent['status']!='not_executed' or result!=parent['result']:raise ValueError()
        elif result is not None:raise ValueError()
        return {k:value[k] for k in ('upgrade_id','deployment_id','status','epoch','expected_epoch','origin_current_session','result')}|{
            'id':identity,'label':REVIEW_LABELS[value['status']]}
    except (ValueError,KeyError,TypeError):
        raise UpgradePeerError('原核对记录的部署、任务或结束结果不匹配，请刷新。') from None


def recovery_record(value,parent):
    try:
        if (not isinstance(value,dict) or value.get('upgrade_id')!=parent['id']
                or value.get('deployment_id')!=parent['deployment_id'] or value.get('expected_head')!=parent['expected_head']
                or value.get('action') not in RECOVERY_ACTIONS or value.get('status') not in REVIEW_LABELS
                or not _integer(value.get('epoch')) or not _integer(value.get('expected_epoch'),1)
                or not _integer(value.get('maintenance_epoch'),1) or type(value.get('origin_current_session')) is not bool
                or not all(_time(value.get(k)) for k in ('created_at','updated_at','expires_at'))):raise ValueError()
        identity=_uuid(value['id']);result=value.get('result');verified=False;stage=None
        if value['status']=='succeeded':
            if (not isinstance(result,dict) or result.get('original_id')!=parent['id']
                    or result.get('deployment_id')!=parent['deployment_id']
                    or type(result.get('resources_verified')) is not bool):raise ValueError()
            verified=result['resources_verified'];stage=result.get('stage')
            if value['action']=='continue-original':
                if (stage not in ('complete','published') or not verified or parent['status']!='succeeded'
                        or result.get('head_fingerprint')!=parent['result']['head_fingerprint']
                        or result.get('maintenance_epoch')!=parent['result']['root_epoch']):raise ValueError()
                if stage=='published' and result.get('next_action')!='restore-business':raise ValueError()
            elif (result.get('head_fingerprint')!=parent['expected_head'] or stage not in (*RECOVERY_PHASES,'resource_observation_required')
                    or verified!=(stage in RECOVERY_PHASES)):raise ValueError()
        elif result is not None:raise ValueError()
        label=REVIEW_LABELS[value['status']]
        if value['action']=='continue-original':
            label={'queued':'继续原任务已排队','running':'正在继续原任务','succeeded':'原任务已继续完成',
                'failed':'原任务尚未继续完成','needs_recovery':'继续任务已中断，现场已保留'}[value['status']]
            if stage=='published':
                label='版本已发布，业务待恢复' if parent.get('maintenance_pending',False) else '版本已发布，维护已完成'
        elif value['status']=='succeeded':label='原任务现场已检查' if verified else '现场仍有待确认结果'
        return {k:value[k] for k in ('upgrade_id','deployment_id','expected_epoch','expected_head','maintenance_epoch','action',
            'status','epoch','origin_current_session')}|{'id':identity,'label':label,'resources_verified':verified,'stage':stage}
    except (ValueError,KeyError,TypeError):
        raise UpgradePeerError('原任务恢复记录的范围或完成凭据不匹配，请刷新。') from None


def cleanup_available(catalog):
    value=catalog.get('application_upgrade_cleanup_control') if isinstance(catalog,dict) else None
    return (isinstance(value,dict) and type(value.get('protocol')) is int and value['protocol']==1
        and value.get('asynchronous') is True and value.get('configured') is True)


CLEANUP_LABELS={'queued':'发布收尾已排队','running':'正在核对发布收尾','succeeded':'发布收尾已完成',
    'needs_recovery':'发布收尾尚未完成','expired':'收尾确认已过期','rejected':'收尾确认未获准执行'}
CLEANUP_HELP={'not_applicable':'原记录没有可执行的发布收尾。','available':'核对当前应用与保留资源后，仅完成原发布收尾，不重做升级。',
    'pending':'后台正在处理原发布收尾，刷新只读取进度。','complete':'原发布收尾已有完成凭据。',
    'executor_unavailable':'目标尚未配置完整的收尾执行能力，请先核对目标维护代理。',
    'authorization_required':'需要覆盖当前部署、原升级及收尾动作的有效维护授权。',
    'original_inspection_required':'原发布或维护现场已经变化，需要先核对原记录，不能直接结束维护。'}


def _cleanup_proof(value,parent):
    if (not isinstance(value,dict) or set(value)!={'upgrade_id','head_fingerprint','completion_id'}
            or value['upgrade_id']!=parent['id'] or parent['status']!='succeeded'
            or value['head_fingerprint']!=parent['result']['head_fingerprint']):raise ValueError()
    _uuid(value['completion_id']);return dict(value)


def cleanup_record(value,parent):
    try:
        if (not isinstance(value,dict) or set(value)!={'id','upgrade_id','deployment_id','expected_head','expected_epoch',
                'status','epoch','created_at','expires_at','error_code','result'}
                or value['upgrade_id']!=parent['id'] or value['deployment_id']!=parent['deployment_id']
                or parent['status']!='succeeded' or value['expected_head']!=parent['result']['head_fingerprint']
                or not _integer(value['expected_epoch'],1) or not _integer(value['epoch'])
                or not all(_time(value[k]) for k in ('created_at','expires_at'))
                or value['status'] not in CLEANUP_LABELS or not isinstance(value['error_code'],str)
                or len(value['error_code'])>100):raise ValueError()
        _uuid(value['id'])
        result=_cleanup_proof(value['result'],parent) if value['status']=='succeeded' else None
        if value['status']!='succeeded' and value['result'] is not None:raise ValueError()
        return {**value,'result':result,'label':CLEANUP_LABELS[value['status']]}
    except (ValueError,KeyError,TypeError):
        raise UpgradePeerError('发布收尾记录的原请求、版本或完成凭据不匹配。') from None


def validate_retry_intent(data,parent,scope):
    fields=set(scope)|{'epoch','key','target_release','expected_head','operation_id','attempt_number'}
    if (not isinstance(data,dict) or set(data)!=fields or any(data[k]!=v for k,v in scope.items())
            or not _integer(data['epoch'],1) or not isinstance(data['key'],str) or not 8<=len(data['key'])<=200
            or type(data['attempt_number']) is not int
            or any(data[k]!=parent[k] for k in ('target_release','expected_head','operation_id','attempt_number'))):
        raise ValueError('确认不属于当前部署、会话或原升级目标。')


def retry_available(catalog):
    value=catalog.get('application_upgrade_retry_control')
    return (isinstance(value,dict) and type(value.get('protocol')) is int and value['protocol']==1
        and value.get('asynchronous') is True and value.get('configured') is True)


class UpgradePeer:
    def __init__(self,caller,deployment,*,enabled,recovery_enabled=False,cleanup_enabled=False,retry_enabled=False):
        if (not callable(caller) or not isinstance(deployment,str) or not re.fullmatch('[A-Za-z0-9._-]{1,100}',deployment)
                or type(enabled) is not bool or type(recovery_enabled) is not bool or type(cleanup_enabled) is not bool
                or type(retry_enabled) is not bool):raise UpgradePeerError('必须选择明确的部署和已核验代理。')
        self.caller,self.deployment,self.enabled=caller,deployment,enabled
        self.recovery_enabled=recovery_enabled
        self.cleanup_enabled=cleanup_enabled
        self.retry_enabled=retry_enabled

    def _call(self,name,values):
        if not self.enabled:raise UpgradePeerError('当前代理版本尚未开放升级记录与核对页面。')
        return self.caller(name,{**values,'deployment_id':self.deployment})

    def catalog(self,**binding):
        value=self._call('application_upgrade_catalog',binding)
        if (not isinstance(value,dict) or value.get('deployment_id')!=self.deployment
                or type(value.get('supported')) is not bool or not _digest(value.get('current_release'))
                or not _digest(value.get('expected_head')) or type(value.get('maintenance_pending',False)) is not bool
                or (value.get('maintenance_pending',False) and value['supported'])):
            raise UpgradePeerError('当前应用版本元数据无法核对。')
        version=value.get('current_version',value['current_release'][:12])
        if not isinstance(version,str) or not 1<=len(version)<=80:raise UpgradePeerError('当前版本名称无效。')
        targets={value['current_release']:version}
        available=value.get('versions',[])
        if not isinstance(available,list) or len(available)>32:raise UpgradePeerError('版本清单无效。')
        for row in available:
            if (not isinstance(row,dict) or not _digest(row.get('release_digest'))
                    or not isinstance(row.get('version'),str) or not 1<=len(row['version'])<=80):
                raise UpgradePeerError('版本清单范围无效。')
            targets[row['release_digest']]=row['version']
        return {'current_release':value['current_release'],'current_version':version,'upgrade_available':value['supported'],
            'maintenance_pending':value.get('maintenance_pending',False),'target_versions':targets,
            'expected_head':value['expected_head'],
            'available_versions':[{'release_digest':row['release_digest'],'version':row['version']} for row in available]}

    def create_record(self,value,target,head):
        row=upgrade_record(value,self.deployment)
        if (row['target_release']!=target or row['expected_head']!=head or row['mode']!='upgrade'
                or row['attempt_number']!=1):
            raise UpgradePeerError('升级响应不属于本次批准版本和原部署。')
        return row

    def create_by_key(self,key,target,head,**binding):
        value=self.caller('application_upgrade_key',{'request_key':key,**binding})
        return self.create_record(value,target,head) if value is not None else None

    def create(self,key,target,head,**binding):
        catalog=self.catalog(**binding)
        if (not catalog['upgrade_available'] or catalog['expected_head']!=head
                or target not in {r['release_digest'] for r in catalog['available_versions']}):
            raise UpgradePeerError('批准版本或当前部署已变化，请刷新后核对。')
        value=self._call('application_upgrade_submit',{'request_key':key,'target_release':target,
            'expected_head':head,'confirmation':'UPGRADE APPLICATION ONLY',**binding})
        return self.create_record(value,target,head)

    def history(self,cursor=None,**binding):
        if cursor is not None:_uuid(cursor)
        value=self._call('application_upgrade_records',{'cursor':cursor,**binding})
        if (not isinstance(value,dict) or value.get('deployment_id')!=self.deployment
                or not isinstance(value.get('items'),list) or len(value['items'])>25):
            raise UpgradePeerError('升级记录清单无法核对。')
        rows=[upgrade_record(row,self.deployment) for row in value['items']]
        if len({row['id'] for row in rows})!=len(rows):raise UpgradePeerError('升级记录清单包含重复任务。')
        next_cursor=value.get('next_cursor')
        if next_cursor is not None and (not rows or _uuid(next_cursor)!=rows[-1]['id']):
            raise UpgradePeerError('升级历史游标不属于当前结果。')
        return {'entries':rows,'next_cursor':next_cursor}

    def record(self,identity,**binding):
        identity=_uuid(identity)
        value=upgrade_record(self._call('application_upgrade_record',{'id':identity,**binding}),self.deployment)
        if value['id']!=identity:raise UpgradePeerError('响应不属于所选原升级。')
        return value

    def latest(self,parent,**binding):
        value=self._call('application_upgrade_review_latest',{'upgrade_id':parent['id'],**binding})
        return review_record(value,parent) if value is not None else None

    def retry_capability(self,parent,**binding):
        help_text={'available':'前检没有开始执行升级。修复条件后，可为同一目标创建关联的新尝试；原失败记录保留。',
            'disabled':'此部署暂未开放新的升级尝试。','not_preflight_failure':'原请求需要按已有恢复或收尾流程处理。',
            'successor_exists':'已有后续尝试，请查看其当前结果。','head_changed':'当前版本已变化，不能重放旧目标。',
            'limit_reached':'这条操作已有多次尝试，需要先核对原记录。',
            'authorization_required':'需要该目标版本的升级维护授权。','resources_pending':'部署或保留资源仍需核对，尚不能创建新尝试。'}
        if not self.retry_enabled:
            return {'supported':False,'reason':'disabled','expected_epoch':None,'successor_id':None,'help':help_text['disabled']}
        value=self._call('application_upgrade_retry_capability',{'id':parent['id'],**binding})
        try:
            if (not isinstance(value,dict) or value.get('id')!=parent['id'] or value.get('deployment_id')!=self.deployment
                    or value.get('asynchronous') is not True or type(value.get('supported')) is not bool
                    or value.get('reason') not in help_text or value.get('target_release')!=parent['target_release']
                    or value.get('expected_head')!=parent['expected_head']
                    or value['supported']!=(value['reason']=='available')):raise ValueError()
            if value['supported']:
                if (parent['status']!='failed' or parent['root_epoch'] is not None
                        or not _integer(value.get('expected_epoch'),1) or value['expected_epoch']!=parent['epoch']):raise ValueError()
            elif value.get('expected_epoch') is not None:raise ValueError()
            successor=value.get('successor_id')
            if value['reason']=='successor_exists':
                if _uuid(successor)==parent['id']:raise ValueError()
            elif successor is not None:raise ValueError()
            return {k:value[k] for k in ('supported','reason','expected_epoch','successor_id')}|{'help':help_text[value['reason']]}
        except (ValueError,KeyError,TypeError):raise UpgradePeerError('前检重试的原请求、代次或目标无法核对。') from None

    def _retry_record(self,value,parent):
        row=upgrade_record(value,self.deployment)
        if (row['id']==parent['id'] or row['previous_attempt_id']!=parent['id']
                or (row['operation_id'],row['attempt_number'])!=(parent['operation_id'],parent['attempt_number']+1)
                or any(row[k]!=parent[k] for k in ('target_release','expected_head','mode','reverts'))):
            raise UpgradePeerError('返回的升级尝试不属于所确认的原操作。')
        return row

    def retry_by_key(self,key,parent,**binding):
        if not self.retry_enabled:raise UpgradePeerError('当前代理尚未开放前检重试。')
        value=self.caller('application_upgrade_key',{'request_key':key,**binding})
        return self._retry_record(value,parent) if value is not None else None

    def retry_submit(self,key,parent,epoch,**binding):
        state=self.retry_capability(parent,**binding)
        if not state['supported'] or state['expected_epoch']!=epoch:raise UpgradePeerError('原前检状态已变化，请查看原记录。')
        value=self._call('application_upgrade_retry',{'request_key':key,'retry_of':parent['id'],
            'expected_retry_epoch':epoch,'target_release':parent['target_release'],'expected_head':parent['expected_head'],
            'mode':parent['mode'],'reverts':parent['reverts'],'confirmation':'RETRY PREFLIGHT APPLICATION ONLY',**binding})
        return self._retry_record(value,parent)

    def capability(self,parent,**binding):
        value=self._call('application_upgrade_review_capability',{'upgrade_id':parent['id'],**binding})
        if not isinstance(value,dict) or type(value.get('supported')) is not bool or value.get('asynchronous') is not True:
            raise UpgradePeerError('代理核对能力无法核验。')
        if value['supported'] and (value.get('action') not in ('inspect-and-finish-unexecuted','read-original-result')
                or not _integer(value.get('expected_epoch'),1) or value['expected_epoch']!=parent['epoch']):
            raise UpgradePeerError('原升级状态刚刚更新，请刷新。')
        return {'supported':value['supported'],'expected_epoch':value.get('expected_epoch')}

    def by_key(self,key,parent,**binding):
        if not self.enabled:raise UpgradePeerError('代理尚未提供核对能力。')
        value=self.caller('application_upgrade_review_key',{'request_key':key,**binding})
        return review_record(value,parent) if value is not None else None

    def submit(self,key,parent,epoch,**binding):
        value=self._call('application_upgrade_review_submit',{'request_key':key,'upgrade_id':parent['id'],
            'expected_epoch':epoch,'confirmation':'REVIEW UNEXECUTED UPGRADE',**binding})
        return review_record(value,parent)

    def recovery_capability(self,parent,**binding):
        if not self.recovery_enabled:return {'supported':False,'actions':[]}
        value=self._call('application_upgrade_recovery_capability',{'upgrade_id':parent['id'],**binding})
        if not isinstance(value,dict) or type(value.get('supported')) is not bool or value.get('asynchronous') is not True:
            raise UpgradePeerError('原任务恢复能力无法核验。')
        actions=value.get('actions',[])
        if (not isinstance(actions,list) or len(actions)!=len(set(actions)) or any(a not in RECOVERY_ACTIONS for a in actions)
                or value['supported'] and (not _integer(value.get('expected_epoch'),1) or value['expected_epoch']!=parent['epoch']
                    or 'inspect-original' not in actions)):
            raise UpgradePeerError('原任务恢复能力已变化，请刷新。')
        return {'supported':value['supported'],'actions':actions if value['supported'] else []}

    def recovery_latest(self,parent,**binding):
        if not self.recovery_enabled:return None
        value=self._call('application_upgrade_recovery_latest',{'upgrade_id':parent['id'],**binding})
        return recovery_record(value,parent) if value is not None else None

    def recovery_by_key(self,key,parent,action,**binding):
        if not self.recovery_enabled or action not in RECOVERY_ACTIONS:raise UpgradePeerError('此入口尚未开放原任务恢复。')
        value=self.caller('application_upgrade_recovery_key',{'request_key':key,**binding})
        if value is None:return None
        row=recovery_record(value,parent)
        if row['action']!=action:raise UpgradePeerError('确认已绑定另一种原任务操作。')
        return row

    def recovery_submit(self,key,parent,epoch,action,**binding):
        if action not in self.recovery_capability(parent,**binding)['actions']:raise UpgradePeerError('原任务当前不能执行这个操作。')
        value=self._call('application_upgrade_recovery_submit',{'request_key':key,'upgrade_id':parent['id'],
            'expected_epoch':epoch,'action':action,'confirmation':'CONTINUE ORIGINAL UPGRADE' if action=='continue-original' else 'INSPECT ORIGINAL UPGRADE',**binding})
        row=recovery_record(value,parent)
        if row['action']!=action:raise UpgradePeerError('代理返回了另一种原任务操作。')
        return row

    def cleanup_status(self,parent,**binding):
        if not self.cleanup_enabled:return None
        try:
            value=self._call('application_upgrade_cleanup_status',{'upgrade_id':parent['id'],**binding})
            fields={'upgrade_id','deployment_id','latest','pending','supported','expected_epoch','reason','completion','admission_expired'}
            if (not isinstance(value,dict) or set(value) not in (fields,fields|{'business_pending'})
                    or value['upgrade_id']!=parent['id'] or value['deployment_id']!=self.deployment
                    or any(type(value[k]) is not bool for k in ('pending','supported','admission_expired'))
                    or type(value.get('business_pending',False)) is not bool
                    or value['reason'] not in CLEANUP_HELP):raise ValueError()
            latest=cleanup_record(value['latest'],parent) if value['latest'] is not None else None
            proof=_cleanup_proof(value['completion'],parent) if value['completion'] is not None else None
            if (value['reason']=='complete')!=(proof is not None):raise ValueError()
            if proof is not None and value.get('business_pending',False):raise ValueError()
            if value['supported']!=(value['reason']=='available'):raise ValueError()
            if value['supported']:
                if (value['reason']!='available' or value['pending'] or not parent['maintenance_pending']
                        or not _integer(value['expected_epoch'],1)):raise ValueError()
            elif value['expected_epoch'] is not None:raise ValueError()
            if value['pending'] and (latest is None or latest['status'] not in ('queued','running')):raise ValueError()
            if latest and latest['status']=='running' and not value['pending']:raise ValueError()
            expected_pending=bool(latest and (latest['status']=='running'
                or latest['status']=='queued' and not value['admission_expired']))
            if value['pending']!=expected_pending:raise ValueError()
            if value['reason']=='pending' and not value['pending']:raise ValueError()
            if value['pending'] and value['reason'] not in ('pending','complete'):raise ValueError()
            if latest and latest['status']=='succeeded' and latest['result']!=proof:raise ValueError()
            if value['admission_expired']:
                if latest is None or latest['status']!='queued' or value['pending']:raise ValueError()
                latest={**latest,'label':'排队确认已过期，可以重新确认收尾'}
            if latest and latest['status']=='needs_recovery':
                labels={'authorization_required':'维护授权已失效，原收尾仍保留',
                    'capacity_verification_required':'原容量记录或物理存储仍需核对',
                    'resource_verification_required':'当前应用或保留资源未通过核对',
                    'result_verification_required':'原收尾尚无可确认的完成结果'}
                latest={**latest,'label':labels.get(latest['error_code'],latest['label'])}
            business=value.get('business_pending',False)
            help=CLEANUP_HELP[value['reason']]
            if business:
                help+=' 将恢复本次维护前的接收与发送开关，再核对业务并完成收尾；原先关闭的渠道继续关闭。需要对应的恢复业务维护授权。'
            return {**value,'latest':latest,'completion':proof,'help':help,'business_pending':business,
                'confirmation_label':'确认恢复原业务开关并完成收尾' if business else '确认仅核对并完成原发布收尾',
                'button_label':'恢复业务并收尾' if business else '完成发布收尾'}
        except (ValueError,KeyError,TypeError):
            raise UpgradePeerError('发布收尾能力、代次或完成凭据不匹配。') from None

    def cleanup_by_key(self,key,parent,**binding):
        if not self.cleanup_enabled:raise UpgradePeerError('目标尚未提供发布收尾入口。')
        value=self._call('application_upgrade_cleanup_key',{'request_key':key,'upgrade_id':parent['id'],**binding})
        return cleanup_record(value,parent) if value is not None else None

    def cleanup_submit(self,key,parent,epoch,**binding):
        value=self.cleanup_status(parent,**binding)
        if value is None or not value['supported'] or value['expected_epoch']!=epoch:raise UpgradePeerError('原发布收尾状态已经变化。')
        result=self._call('application_upgrade_cleanup_submit',{'request_key':key,'upgrade_id':parent['id'],
            'expected_epoch':epoch,'confirmation':'FINISH PUBLISHED UPGRADE',**binding})
        return cleanup_record(result,parent)

    def detail(self,identity,**binding):
        parent=self.record(identity,**binding);review=self.latest(parent,**binding)
        recovery=self.recovery_latest(parent,**binding)
        active=bool(review and review['status'] in ('queued','running') or recovery and recovery['status'] in ('queued','running'))
        pending=parent['status'] in ('queued','running') or active
        needs_review=parent['status']=='needs_recovery' or (parent['status']=='not_executed' and review and review['status'] in ('failed','needs_recovery'))
        capability=self.capability(parent,**binding) if needs_review and not active else {'supported':False}
        explanations={'needs_recovery':'原升级的结果尚未确认。先核对原请求，不要重复创建升级。',
            'queued':'原升级已排队。此页只读取进度，刷新不会再次提交。',
            'running':'后台正在处理原升级。此页只读取进度，刷新不会再次提交。',
            'failed':'本次升级未取得完成结果，请核对原记录后再操作。',
            'succeeded':'应用版本已更新；这里保留本次原请求的完成记录。',
            'not_executed':'已确认原升级未执行，原请求已结束。后续升级需要重新检查部署条件。',
            'aborted':'已核对并结束未切换的升级准备，原应用版本保持。原失败记录、备份和子任务继续保留；后续升级需要重新检查部署条件。'}
        if parent['maintenance_pending']:
            explanations['succeeded']='应用版本已经更新，但原容量收尾尚未确认。请由部署管理员核对原维护记录，不要再次升级。'
        actions=[]
        if not pending and parent['status']=='needs_recovery' and not capability['supported']:
            supported=self.recovery_capability(parent,**binding)['actions']
            for action in supported:
                if action=='continue-original' and not (recovery and recovery['action']=='inspect-original'
                        and recovery['status']=='succeeded' and recovery['resources_verified']):continue
                label,help_text=RECOVERY_ACTIONS[action]
                actions.append({'action':action,'label':label,'help':help_text})
        running_label=recovery['label'] if recovery and recovery['status'] in ('queued','running') else review['label'] if review else parent['label']
        cleanup=self.cleanup_status(parent,**binding) if parent['status']=='succeeded' else None
        if cleanup:
            pending=pending or cleanup['pending']
            if cleanup['reason']=='complete':
                parent={**parent,'maintenance_pending':False,'label':LABELS['succeeded']}
                explanations['succeeded']='应用版本与原发布收尾均已有完成记录。'
            elif parent['maintenance_pending']:explanations['succeeded']='应用版本已经更新。以下保留原请求的维护收尾记录。'
            if cleanup['pending']:running_label=cleanup['latest']['label'];active=True
        retry=self.retry_capability(parent,**binding) if parent['status']=='failed' else None
        return {'upgrade':parent,'review':review,'recovery':recovery,'recovery_actions':actions,
            'retry':retry,'can_retry':bool(retry and retry['supported'] and not pending),
            'cleanup':cleanup,'can_cleanup':bool(cleanup and cleanup['supported'] and not pending),
            'pending':pending,'can_review':capability['supported'] and not pending,
            'title':running_label if active else parent['label'],'explanation':explanations[parent['status']]}
