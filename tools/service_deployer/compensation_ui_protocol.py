"""Shared stdlib-only compensation management peer, copied byte-for-byte."""
import re
from .upgrade_ui_protocol import UpgradePeerError, _uuid, _digest, _integer


REASONS={
    'not_applicable':('当前没有可执行的兼容代码恢复','先查看原升级的检查结果。'),
    'executor_unavailable':('目标尚未开放此恢复能力','原任务记录仍可查看，请核对目标安装版本和维护配置。'),
    'proposal_available':('可以准备兼容代码恢复','先建立与原升级关联的恢复记录，此操作不会启动或停止服务。'),
    'authorization_available':('等待确认兼容代码恢复','确认后后台会核对现场并恢复兼容版本，可能短暂停止会话服务；不会用旧备份覆盖现有数据。'),
    'authorization_required':('需要有效的维护授权','请兑换覆盖当前部署、原任务及对应动作的维护凭据，再返回此记录。'),
    'original_inspection_required':('原任务现场需要核对','当前证据或维护状态不满足执行条件，不能把检查完成当作恢复成功。'),
    'queued':('兼容代码恢复已排队','后台将按原恢复记录处理。'),
    'running':('正在恢复兼容代码','后台正在处理原恢复记录。'),
    'cleanup_pending':('兼容版本已发布，收尾待完成','已有兼容版本发布记录，原维护收尾尚未确认；仍需核对实际业务可用性。'),
    'business_restore_pending':('兼容版本已发布，原业务待恢复','确认后核对并恢复原渠道开关，再完成维护收尾。此操作需要恢复业务和收尾两项维护授权。'),
    'cleanup_executor_unavailable':('兼容版本已发布，目标尚未开放收尾','已有发布记录，但当前目标缺少完整的收尾执行能力。请部署具备该能力的维护代理，再完成原维护收尾；当前业务可用性仍需核对。'),
    'published':('兼容版本发布与收尾已完成','发布与收尾均有完成记录，请核对实际业务可用性。'),
    'historical_publication':('这是历史恢复记录','当前版本已发生变化，此处保留原发布和收尾证据。')}
STATES=frozenset(('proposed','running','needs_recovery','published'))
GRANTS=frozenset(('queued','expired','rejected','running','needs_recovery','succeeded'))


def feature_available(catalog):
    value=catalog.get('application_compensation_control') if isinstance(catalog,dict) else None
    return (isinstance(value,dict) and type(value.get('protocol')) is int and value['protocol'] in (1,2)
            and value.get('asynchronous') is True and value.get('configured') is True)


def operation_record(value,deployment,original):
    if (not isinstance(value,dict) or set(value)!={'id','original_id','deployment_id','state'}
            or value['original_id']!=original or value['deployment_id']!=deployment or value['state'] not in STATES):
        raise ValueError()
    _uuid(value['id'])
    return dict(value)


def grant_record(value,operation,expected_epoch=None,*,extended=False):
    fields={'id','operation_id','status','epoch','root_epoch'}
    if extended:fields|={'maintenance_epoch','admission_expired'}
    if (not isinstance(value,dict) or set(value)!=fields or value['operation_id']!=operation
            or value['status'] not in GRANTS or not _integer(value['epoch'])):raise ValueError()
    _uuid(value['id'])
    unclaimed=value['status'] in ('queued','expired','rejected')
    if unclaimed:
        if value['epoch']!=0 or value['root_epoch'] is not None:raise ValueError()
    elif not _integer(value['root_epoch'],1):raise ValueError()
    if extended:
        if (not _integer(value['maintenance_epoch'],1) or type(value['admission_expired']) is not bool
                or value['admission_expired'] and value['status']!='queued'):raise ValueError()
        expected_epoch=value['maintenance_epoch']
    if expected_epoch is not None and not unclaimed and value['root_epoch']!=expected_epoch+1:raise ValueError()
    return dict(value)


def cleanup_record(value,operation,deployment,expected_epoch=None,*,extended=False):
    fields={'id','operation_id','deployment_id','status','root_epoch'}
    if extended:fields|={'maintenance_epoch','admission_expired'}
    if (not isinstance(value,dict) or set(value)!=fields or value['operation_id']!=operation
            or value['deployment_id']!=deployment or value['status'] not in GRANTS):raise ValueError()
    _uuid(value['id'])
    unclaimed=value['status'] in ('queued','expired','rejected')
    if unclaimed:
        if value['root_epoch'] is not None:raise ValueError()
    elif not _integer(value['root_epoch'],1):raise ValueError()
    if extended:
        if (not _integer(value['maintenance_epoch'],1) or type(value['admission_expired']) is not bool
                or value['admission_expired'] and value['status']!='queued'):raise ValueError()
        expected_epoch=value['maintenance_epoch']
    if expected_epoch is not None and not unclaimed and value['root_epoch']!=expected_epoch+1:raise ValueError()
    return dict(value)


def status_record(value,deployment,original):
    fields={'original_id','deployment_id','operation','grant','publication','cleanup','pending','expected_epoch',
            'can_propose','can_authorize','can_cleanup','reason'}
    flags=('can_propose','can_authorize','can_cleanup')
    if (not isinstance(value,dict) or set(value)!=fields or value['original_id']!=original
            or value['deployment_id']!=deployment or value['reason'] not in REASONS
            or any(type(value[k]) is not bool for k in (*flags,'pending'))
            or sum(value[k] for k in flags)>1 or value['pending'] and any(value[k] for k in flags)):
        raise ValueError()
    if any(value[k] for k in flags):
        if not _integer(value['expected_epoch'],1):raise ValueError()
    elif value['expected_epoch'] is not None:raise ValueError()
    result=dict(value);operation=value['operation']
    if operation is None:
        if (any(value[k] is not None for k in ('grant','publication','cleanup'))
                or value['can_authorize'] or value['can_cleanup'] or value['pending']):raise ValueError()
    else:
        result['operation']=operation_record(operation,deployment,original)
        if value['can_propose']:raise ValueError()
        if value['grant'] is not None:result['grant']=grant_record(value['grant'],operation['id'],extended=True)
        pub=value['publication']
        if pub is not None:
            if (operation['state']!='published' or value['grant'] is None or value['grant']['status']!='succeeded'
                    or not isinstance(pub,dict) or set(pub)!={'release_digest','head_fingerprint','maintenance_pending','is_current'}
                    or any(not _digest(pub[k]) for k in ('release_digest','head_fingerprint'))
                    or any(type(pub[k]) is not bool for k in ('maintenance_pending','is_current'))):raise ValueError()
            result['publication']=dict(pub)
        elif operation['state']=='published':raise ValueError()
        if value['cleanup'] is not None:
            if pub is None:raise ValueError()
            result['cleanup']=cleanup_record(value['cleanup'],operation['id'],deployment,extended=True)
        if value['can_cleanup'] and (pub is None or not pub['is_current'] or not pub['maintenance_pending']):raise ValueError()
        if value['can_authorize'] and operation['state'] not in ('proposed','needs_recovery'):raise ValueError()
        active=value['cleanup'] if pub is not None else value['grant']
        actual_pending=bool(active and (active['status']=='running' or active['status']=='queued' and not active['admission_expired']))
        if actual_pending!=value['pending']:raise ValueError()
    result['label'],result['explanation']=REASONS[value['reason']]
    if value['pending'] and value['cleanup'] is not None:
        result['label']='恢复收尾已排队' if value['cleanup']['status']=='queued' else '正在核对并收尾'
    result['actions']=[]
    for flag,kind,label in (('can_propose','propose','准备兼容代码恢复'),
                           ('can_authorize','authorize','确认恢复兼容版本'),('can_cleanup','cleanup','完成恢复收尾')):
        if value[flag]:
            business=kind=='cleanup' and value['reason']=='business_restore_pending'
            confirmation={'propose':'确认建立与原升级关联的恢复记录',
                'authorize':'确认核对现场并恢复兼容版本，可能短暂停止会话服务',
                'cleanup':'确认恢复原业务开关并完成收尾' if business else '确认仅核对并完成原恢复收尾'}[kind]
            result['actions'].append({'kind':kind,'label':'恢复业务并收尾' if business else label,'confirmation_label':confirmation})
    return result


class CompensationPeer:
    def __init__(self,call,deployment,original,*,enabled=False):
        if (not callable(call) or not isinstance(deployment,str)
                or re.fullmatch('[A-Za-z0-9._-]{1,100}',deployment) is None or type(enabled) is not bool):raise ValueError()
        self.call,self.deployment,self.original,self.enabled=call,deployment,_uuid(original),enabled

    def _request(self,method,values,binding):
        if not self.enabled:raise UpgradePeerError('目标尚未开放兼容代码恢复。')
        if set(binding)!={'actor_digest','session_digest'} or any(not _digest(v) for v in binding.values()):
            raise UpgradePeerError('维护绑定无效。')
        return self.call(method,values|binding)

    def status(self,**binding):
        if not self.enabled:return None
        try:
            return status_record(self._request('application_compensation_status',{
                'original_id':self.original,'deployment_id':self.deployment},binding),self.deployment,self.original)
        except (ValueError,KeyError,TypeError):raise UpgradePeerError('目标恢复状态响应不匹配。') from None

    def proposal_by_key(self,key,**binding):
        try:
            value=self._request('application_compensation_key',{'request_key':key,'original_id':self.original,
                'deployment_id':self.deployment},binding)
            return None if value is None else operation_record(value,self.deployment,self.original)
        except (ValueError,KeyError,TypeError):raise UpgradePeerError('原恢复记录响应不匹配。') from None

    def propose(self,key,epoch,**binding):
        if not _integer(epoch,1):raise UpgradePeerError('原升级代次无效。')
        try:
            return operation_record(self._request('application_compensation_propose',{'request_key':key,
                'original_id':self.original,'deployment_id':self.deployment,'expected_epoch':epoch,
                'confirmation':'COMPENSATE ORIGINAL UPGRADE'},binding),self.deployment,self.original)
        except (ValueError,KeyError,TypeError):raise UpgradePeerError('原恢复记录响应不匹配。') from None

    def grant_by_key(self,key,operation,epoch,**binding):
        try:
            _uuid(operation)
            if not _integer(epoch,1):raise ValueError()
            value=self._request('application_compensation_grant_key',{'request_key':key,'operation_id':operation},binding)
            return None if value is None else grant_record(value,operation,epoch)
        except (ValueError,KeyError,TypeError):raise UpgradePeerError('原恢复授权响应不匹配。') from None

    def authorize(self,key,operation,epoch,**binding):
        try:
            _uuid(operation)
            if not _integer(epoch,1):raise ValueError()
            return grant_record(self._request('application_compensation_authorize',{'request_key':key,
                'operation_id':operation,'expected_epoch':epoch,'confirmation':'AUTHORIZE ORIGINAL COMPENSATION'},binding),operation,epoch)
        except (ValueError,KeyError,TypeError):raise UpgradePeerError('原恢复授权响应不匹配。') from None

    def cleanup_by_key(self,key,operation,epoch,**binding):
        try:
            _uuid(operation)
            if not _integer(epoch,1):raise ValueError()
            value=self._request('application_compensation_cleanup_key',{'request_key':key,'operation_id':operation},binding)
            return None if value is None else cleanup_record(value,operation,self.deployment,epoch)
        except (ValueError,KeyError,TypeError):raise UpgradePeerError('原收尾记录响应不匹配。') from None

    def cleanup_submit(self,key,operation,epoch,*,restore_business=False,**binding):
        try:
            _uuid(operation)
            if not _integer(epoch,1) or type(restore_business) is not bool:raise ValueError()
            return cleanup_record(self._request('application_compensation_cleanup_submit',{'request_key':key,
                'operation_id':operation,'expected_epoch':epoch,'confirmation':
                    'RESTORE BUSINESS AND FINISH COMPENSATION' if restore_business else 'FINISH PUBLISHED COMPENSATION'},binding),
                    operation,self.deployment,epoch)
        except (ValueError,KeyError,TypeError):raise UpgradePeerError('原收尾记录响应不匹配。') from None

    @staticmethod
    def _action(kind,epoch,operation):
        if kind not in ('propose','authorize','cleanup') or not _integer(epoch,1):
            raise UpgradePeerError('恢复动作或代次无效。')
        if kind=='propose':
            if operation is not None:raise UpgradePeerError('新恢复提案不能替换原操作。')
        else:
            try:_uuid(operation)
            except (ValueError,TypeError):raise UpgradePeerError('原恢复操作身份无效。') from None

    def lookup(self,kind,key,epoch,operation,**binding):
        self._action(kind,epoch,operation)
        if kind=='propose':return self.proposal_by_key(key,**binding)
        if kind=='authorize':return self.grant_by_key(key,operation,epoch,**binding)
        return self.cleanup_by_key(key,operation,epoch,**binding)

    def submit_action(self,kind,key,epoch,operation,**binding):
        self._action(kind,epoch,operation)
        state=self.status(**binding)
        flag={'propose':'can_propose','authorize':'can_authorize','cleanup':'can_cleanup'}[kind]
        current=state['operation']['id'] if state and state['operation'] else None
        if not state or not state[flag] or state['expected_epoch']!=epoch or current!=operation:
            raise UpgradePeerError('原恢复的阶段、授权或维护代次已经变化。')
        if kind=='propose':return self.propose(key,epoch,**binding)
        if kind=='authorize':return self.authorize(key,operation,epoch,**binding)
        return self.cleanup_submit(key,operation,epoch,restore_business=state['reason']=='business_restore_pending',**binding)
