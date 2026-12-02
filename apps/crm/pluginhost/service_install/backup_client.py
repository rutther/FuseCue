"""Validated deployment backup metadata; no service or deployment engine import."""
import re
from .client import ControlClient,InstallationUnavailable,_uuid,_binding,_number,_request_key


def backup_record(data,installation_id,identity=None):
    try:
        if (not isinstance(data,dict) or data.get('installation_id')!=installation_id
                or data.get('kind')!='backup' or data.get('status') not in ('queued','running','needs_recovery','succeeded')
                or data.get('state')!=data['status'] or not isinstance(data.get('phase'),str)
                or not re.fullmatch('[a-z_]{1,48}',data['phase']) or type(data.get('epoch')) is not int or data['epoch']<0
                or not _number(data.get('created_at')) or not _number(data.get('updated_at'))
                or (identity is not None and data.get('id')!=identity)
                or ('origin_current_session' in data and type(data['origin_current_session']) is not bool)):
            raise ValueError()
        result={key:data[key] for key in ('kind','status','state','phase','epoch','created_at','updated_at')}
        receipt=_uuid(data['service_operation_id']) if data.get('service_operation_id') is not None else None
        if data['status']=='succeeded' and (receipt is None or data['phase']!='complete'):raise ValueError()
        return {**result,'id':_uuid(data['id']),'installation_id':installation_id,'service_operation_id':receipt,
                'origin_current_session':data.get('origin_current_session',False)}
    except (ValueError,TypeError,KeyError,OverflowError):
        raise InstallationUnavailable('备份记录的安装、状态或完成凭据无法核对。') from None


def resume_record(data,installation_id,backup_id,identity=None):
    try:
        if (not isinstance(data,dict) or data.get('backup_id')!=backup_id
                or (identity is not None and data.get('id')!=identity)
                or data.get('status') not in ('queued','running','succeeded','failed','needs_recovery')
                or type(data.get('epoch')) is not int or data['epoch']<0
                or any(not _number(data.get(key)) for key in ('expires_at','created_at','updated_at'))
                or data.get('error_code') not in ('','request_expired','original_state_changed','inspection_required','controller_interrupted')):
            raise ValueError()
        result=data.get('result')
        if data['status']=='succeeded':
            result=backup_record(result,installation_id,backup_id)
            if result['status']!='succeeded':raise ValueError()
        elif result is not None:raise ValueError()
        return {**{key:data[key] for key in ('backup_id','status','epoch','expires_at','created_at','updated_at','error_code')},
                'id':_uuid(data['id']),'result':result}
    except (ValueError,TypeError,KeyError,OverflowError):
        raise InstallationUnavailable('原备份核对请求的范围或状态无法验证。') from None


class BackupClient(ControlClient):
    def _scope(self,installation_id):
        identity=_uuid(installation_id);catalog=self.catalog();feature=catalog.get('backup_control') or {}
        if feature.get('protocol')!=1 or feature.get('asynchronous') is not True:
            raise InstallationUnavailable('目标运行版本尚未开放备份管理协议。')
        installed=catalog.get('completed_installation')
        if installed is None or installed['id']!=identity:
            raise InstallationUnavailable('备份目标与当前已确认安装不匹配。')
        return identity

    def capability(self,installation_id):
        identity=_uuid(installation_id);feature=self.catalog().get('backup_control') or {}
        if feature.get('protocol')!=1 or feature.get('asynchronous') is not True:
            return {'supported':False,'reason':'agent_upgrade_required'}
        self._scope(identity)
        data=self._call('backup_capability',{'installation_id':identity})
        if (not isinstance(data,dict) or data.get('installation_id')!=identity
                or type(data.get('protocol')) is not int or data['protocol']!=1 or data.get('asynchronous') is not True
                or type(data.get('supported')) is not bool or data.get('reason') not in ('','installed_release_or_adapter_unavailable')):
            raise InstallationUnavailable('备份能力或安装范围不匹配。')
        return {key:data[key] for key in ('supported','reason')}

    def records(self,installation_id,*,cursor,**binding):
        identity=self._scope(installation_id)
        data=self._call('backup_records',{'installation_id':identity,'cursor':_uuid(cursor) if cursor else None,**_binding(binding)})
        if not isinstance(data,dict) or not isinstance(data.get('records'),list) or len(data['records'])>25:
            raise InstallationUnavailable('备份历史超出范围或格式无效。')
        return {'records':[backup_record(row,identity) for row in data['records']],
            'next_cursor':_uuid(data['next_cursor']) if data.get('next_cursor') else None,
            'active_backup_id':_uuid(data['active_backup_id']) if data.get('active_backup_id') else None}

    def record(self,backup_id,installation_id,**binding):
        identity=self._scope(installation_id);backup_id=_uuid(backup_id)
        return backup_record(self._call('backup_record',{'installation_id':identity,'id':backup_id,**_binding(binding)}),identity,backup_id)

    def create(self,request_key,installation_id,**binding):
        identity=self._scope(installation_id)
        return backup_record(self._call('backup_create',{'installation_id':identity,'request_key':_request_key(request_key),**_binding(binding)}),identity)

    def backup_key(self,request_key,installation_id,**binding):
        identity=self._scope(installation_id)
        data=self._call('backup_request_key',{'request_key':_request_key(request_key),**_binding(binding)})
        return backup_record(data,identity) if data is not None else None

    def resume(self,request_key,backup_id,installation_id,**binding):
        identity=self._scope(installation_id);backup_id=_uuid(backup_id)
        data=self._call('backup_resume_created',{'id':backup_id,'request_key':_request_key(request_key),
            'confirmation':'RESUME UNSTARTED BACKUP',**_binding(binding)})
        return resume_record(data,identity,backup_id)

    def resume_request(self,resume_id,backup_id,installation_id,**binding):
        identity=self._scope(installation_id);resume_id=_uuid(resume_id);backup_id=_uuid(backup_id)
        return resume_record(self._call('backup_resume_request',{'id':resume_id,**_binding(binding)}),identity,backup_id,resume_id)

    def resume_key(self,request_key,backup_id,installation_id,**binding):
        identity=self._scope(installation_id);backup_id=_uuid(backup_id)
        data=self._call('backup_resume_key',{'request_key':_request_key(request_key),**_binding(binding)})
        return resume_record(data,identity,backup_id) if data is not None else None
