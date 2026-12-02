"""Allowlisted restore metadata/admission over the deployment peer protocol."""
import re
from .client import ControlClient,InstallationUnavailable,_uuid,_binding,_number,_request_key
from .backup_client import backup_record


def restore_record(data,installation_id,identity=None,source=None,target_id=None):
    try:
        if (not isinstance(data,dict) or data.get('installation_id')!=installation_id or data.get('kind')!='restore'
                or data.get('status') not in ('queued','running','needs_recovery','awaiting_activation','awaiting_cutover')
                or data.get('state')!=data['status'] or not isinstance(data.get('phase'),str)
                or not re.fullmatch('[a-z_]{1,48}',data['phase']) or type(data.get('epoch')) is not int or data['epoch']<0
                or any(not _number(data.get(k)) for k in ('created_at','updated_at'))
                or (identity is not None and data.get('id')!=identity)
                or (source is not None and data.get('source_backup_id')!=source)
                or (target_id is not None and data.get('target_id')!=target_id)
                or not isinstance(data.get('target_id'),str) or not re.fullmatch('[A-Za-z0-9_-]{1,80}',data['target_id'])
                or not isinstance(data.get('deployment_id'),str) or not re.fullmatch('[A-Za-z0-9_.-]{1,120}',data['deployment_id'])
                or ('origin_current_session' in data and type(data['origin_current_session']) is not bool)):
            raise ValueError()
        receipt=_uuid(data['service_operation_id']) if data.get('service_operation_id') is not None else None
        if data['status']=='awaiting_activation' and (receipt is None or data['phase']!='verified' or data['epoch']<1):raise ValueError()
        if data['status']=='awaiting_cutover' and (receipt is None or data['phase'] not in ('local_enabled','local_ready') or data['epoch']<(3 if data['phase']=='local_ready' else 2)):raise ValueError()
        return {**{k:data[k] for k in ('status','state','kind','phase','epoch','created_at','updated_at','target_id','deployment_id')},
            'id':_uuid(data['id']),'source_backup_id':_uuid(data['source_backup_id']),'installation_id':installation_id,
            'service_operation_id':receipt,'origin_current_session':data.get('origin_current_session',False)}
    except (ValueError,KeyError,TypeError,OverflowError):
        raise InstallationUnavailable('还原记录的来源、目标、状态或完成凭据无法验证。') from None


def followup_record(data,installation_id,restore_id,identity=None,expected_epoch=None):
    try:
        if (not isinstance(data,dict) or data.get('installation_id')!=installation_id or data.get('restore_id')!=restore_id
                or (identity is not None and data.get('id')!=identity)
                or data.get('action') not in ('resume_created','recover_finished','reconcile_original','reconcile_activation','start_local')
                or data.get('status') not in ('queued','running','failed','succeeded','needs_recovery')
                or type(data.get('epoch')) is not int or data['epoch']<0 or type(data.get('expected_epoch')) is not int or data['expected_epoch']<1
                or (expected_epoch is not None and data['expected_epoch']!=expected_epoch)
                or any(not _number(data.get(k)) for k in ('created_at','updated_at','expires_at'))
                or data.get('error_code') not in ('','request_expired','original_state_changed','inspection_required','controller_interrupted')
                or ('origin_current_session' in data and type(data['origin_current_session']) is not bool)):
            raise ValueError()
        result=data.get('result')
        if data['status']=='succeeded':
            result=restore_record(result,installation_id,restore_id)
            allowed=('awaiting_cutover',) if data['action'] in ('reconcile_activation','start_local') else ('awaiting_activation','awaiting_cutover')
            if result['status'] not in allowed or result['epoch']<=data['expected_epoch']:raise ValueError()
        elif result is not None:raise ValueError()
        application=None
        if data['action']=='start_local':
            application=data.get('application')
            if data['status']=='succeeded':
                if (result['phase']!='local_ready' or not isinstance(application,dict)
                        or set(application)!={'container_id','loopback_port','health'}
                        or not isinstance(application['container_id'],str) or not re.fullmatch('[a-f0-9]{64}',application['container_id'])
                        or type(application['loopback_port']) is not int or not 1024<=application['loopback_port']<=65535
                        or not isinstance(application['health'],dict) or set(application['health'])!={'status','instance_id','release_digest'}
                        or application['health']['status']!='ready'
                        or not isinstance(application['health']['instance_id'],str) or not re.fullmatch('[A-Za-z0-9_.-]{1,100}',application['health']['instance_id'])
                        or not isinstance(application['health']['release_digest'],str) or not re.fullmatch('[a-f0-9]{64}',application['health']['release_digest'])):raise ValueError()
            elif application is not None:raise ValueError()
        return {**{k:data[k] for k in ('status','epoch','expected_epoch','action','error_code','created_at','updated_at','expires_at')},
            'id':_uuid(data['id']),'restore_id':restore_id,'installation_id':installation_id,'result':result,
            'origin_current_session':data.get('origin_current_session',False),
            **({'application':application} if data['action']=='start_local' else {})}
    except (ValueError,KeyError,TypeError,OverflowError):
        raise InstallationUnavailable('原任务核对响应的范围、状态或完成凭据无效。') from None


class RestoreClient(ControlClient):
    def reconcile_available(self,installation_id):
        catalog=self.catalog();feature=catalog.get('restore_control') or {}
        self._scope(installation_id,catalog=catalog)
        return feature.get('protocol')==1 and feature.get('asynchronous') is True and 'reconcile-original' in feature.get('actions',[])

    def followup_latest(self,restore_id,installation_id,**binding):
        identity=self._scope(installation_id);restore_id=_uuid(restore_id)
        if not self.reconcile_available(identity):return None
        data=self._call('restore_resume_latest',{'installation_id':identity,'restore_id':restore_id,**_binding(binding)})
        return followup_record(data,identity,restore_id) if data is not None else None

    def followup_key(self,key,restore_id,installation_id,expected_epoch,**binding):
        identity=self._scope(installation_id);restore_id=_uuid(restore_id)
        if not self.reconcile_available(identity):raise InstallationUnavailable('当前版本未开放原任务核对。')
        data=self._call('restore_resume_key',{'request_key':_request_key(key),**_binding(binding)})
        return followup_record(data,identity,restore_id,expected_epoch=expected_epoch) if data is not None else None

    def reconcile(self,key,restore_id,installation_id,expected_epoch,**binding):
        identity=self._scope(installation_id);restore_id=_uuid(restore_id)
        if type(expected_epoch) is not int or expected_epoch<1:raise ValueError('原任务代次无效。')
        if not self.reconcile_available(identity):raise InstallationUnavailable('当前版本未开放原任务核对。')
        row=self.record(restore_id,identity,**binding)
        if row['status']!='needs_recovery' or row['epoch']!=expected_epoch:raise ValueError('原任务状态或代次已变化。')
        data=self._call('restore_reconcile_original',{'installation_id':identity,'id':restore_id,
            'expected_epoch':expected_epoch,'request_key':_request_key(key),'confirmation':'RECONCILE ORIGINAL RESTORE',**_binding(binding)})
        result=followup_record(data,identity,restore_id,expected_epoch=expected_epoch)
        if result['action']!='reconcile_original':raise InstallationUnavailable('响应不是本次原任务核对。')
        return result

    def _scope(self,installation_id,*,catalog=None):
        identity=_uuid(installation_id)
        if catalog is None:catalog=self.catalog()
        feature=catalog.get('restore_control') or {}
        if feature.get('protocol')!=1 or feature.get('asynchronous') is not True:
            raise InstallationUnavailable('目标版本尚未开放还原管理。')
        from pluginhost.deployment_protocol import restore_reference
        reference=restore_reference(feature.get('reference'))
        if ((catalog.get('completed_installation') or {}).get('id')!=identity
                and (reference or {}).get('installation_id')!=identity):
            raise InstallationUnavailable('还原目标与当前安装不匹配。')
        return identity

    def _source(self,source_id,installation,**binding):
        source_id=_uuid(source_id)
        row=backup_record(self._call('backup_record',{'installation_id':installation,'id':source_id,**_binding(binding)}),installation,source_id)
        if row['status']!='succeeded':raise InstallationUnavailable('来源备份尚未完成。')
        return source_id

    def capability(self,source_id,installation_id,**binding):
        feature=self.catalog().get('restore_control') or {}
        if feature.get('protocol')!=1 or feature.get('asynchronous') is not True:
            return {'supported':False,'reason':'agent_upgrade_required','targets':[]}
        installation=self._scope(installation_id);source_id=self._source(source_id,installation,**binding)
        data=self._call('restore_capability',{'source_backup_id':source_id})
        try:
            if (not isinstance(data,dict) or data.get('source_backup_id')!=source_id
                    or type(data.get('protocol')) is not int or data['protocol']!=1 or data.get('asynchronous') is not True
                    or type(data.get('supported')) is not bool or data.get('reason') not in ('','source_or_executor_unavailable')
                    or not isinstance(data.get('targets'),list) or len(data['targets'])>16):raise ValueError()
            targets=[]
            for row in data['targets']:
                if (not isinstance(row,dict) or not isinstance(row.get('id'),str) or not re.fullmatch('[A-Za-z0-9_-]{1,80}',row['id'])
                        or not isinstance(row.get('label'),str) or not 1<=len(row['label'])<=160
                        or not isinstance(row.get('deployment_id'),str) or not re.fullmatch('[A-Za-z0-9_.-]{1,120}',row['deployment_id'])
                        or not _number(row.get('expires_at')) or row['id'] in {r['id'] for r in targets}):raise ValueError()
                targets.append({k:row[k] for k in ('id','label','deployment_id','expires_at')})
            return {'supported':data['supported'],'reason':data['reason'],'targets':targets}
        except (ValueError,TypeError,KeyError):raise InstallationUnavailable('还原目标清单或来源范围无效。') from None

    def record(self,identity,installation_id,**binding):
        installation=self._scope(installation_id);identity=_uuid(identity)
        return restore_record(self._call('restore_record',{'installation_id':installation,'id':identity,**_binding(binding)}),installation,identity)

    def records(self,installation_id,*,cursor,**binding):
        installation=self._scope(installation_id)
        page=self._call('restore_records',{'installation_id':installation,'cursor':_uuid(cursor) if cursor else None,**_binding(binding)})
        if not isinstance(page,dict) or not isinstance(page.get('records'),list) or len(page['records'])>25:
            raise InstallationUnavailable('还原历史格式无效。')
        return {'records':[restore_record(row,installation) for row in page['records']],
            'next_cursor':_uuid(page['next_cursor']) if page.get('next_cursor') else None,
            'active_restore_id':_uuid(page['active_restore_id']) if page.get('active_restore_id') else None}

    def restore_key(self,key,source_id,target_id,installation_id,**binding):
        installation=self._scope(installation_id);source_id=_uuid(source_id)
        row=self._call('restore_request_key',{'request_key':_request_key(key),**_binding(binding)})
        return restore_record(row,installation,source=source_id,target_id=target_id) if row is not None else None

    def create(self,key,source_id,target_id,installation_id,**binding):
        installation=self._scope(installation_id);source_id=self._source(source_id,installation,**binding)
        if not isinstance(target_id,str) or not re.fullmatch('[A-Za-z0-9_-]{1,80}',target_id):raise ValueError('请选择批准目标。')
        row=self._call('restore_create',{'request_key':_request_key(key),'source_backup_id':source_id,'target_id':target_id,**_binding(binding)})
        return restore_record(row,installation,source=source_id,target_id=target_id)
