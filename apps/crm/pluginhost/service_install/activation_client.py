"""Narrow activation peer client; never accepts native commands or paths."""
from .client import ControlClient,InstallationUnavailable,_uuid,_binding,_number,_request_key,Endpoint
from .restore_client import followup_record


def activation_record(data,installation,restore_id,expected_epoch=None):
    try:
        if (not isinstance(data,dict) or data.get('installation_id')!=installation or data.get('restore_id')!=restore_id
                or data.get('status') not in ('queued','running','failed','succeeded','needs_recovery')
                or any(type(data.get(k)) is not int or data[k]<1 for k in ('native_epoch','expected_epoch','root_epoch'))
                or type(data.get('epoch')) is not int or data['epoch']<0
                or (expected_epoch is not None and data['expected_epoch']!=expected_epoch)
                or data.get('root_state') not in ('queued','running','needs_recovery','awaiting_activation','awaiting_cutover','succeeded')
                or data.get('error_code') not in ('','inspection_required','request_expired','controller_interrupted')
                or any(not _number(data.get(k)) for k in ('created_at','updated_at','expires_at'))
                or data.get('channels_changed') is not False or type(data.get('local_enabled')) is not bool
                or data['local_enabled']!=(data['status']=='succeeded')
                or ('origin_current_session' in data and type(data['origin_current_session']) is not bool)):
            raise ValueError()
        operation=_uuid(data['service_operation_id']);result=data.get('result')
        if data['status']=='succeeded':
            if (not isinstance(result,dict) or set(result)!={'id','kind','state','phase','epoch','updated_at'}
                    or result['id']!=operation or result['kind']!='restore' or result['state']!='succeeded' or result['phase']!='complete'
                    or type(result['epoch']) is not int or result['epoch']!=data['native_epoch']+1
                    or not _number(result['updated_at']) or data['root_epoch']<=data['expected_epoch']):raise ValueError()
        elif result is not None:raise ValueError()
        return {k:data[k] for k in ('status','epoch','expected_epoch','native_epoch','error_code','created_at','updated_at','expires_at',
            'root_state','root_epoch','local_enabled','channels_changed')} | {'id':_uuid(data['id']),'restore_id':restore_id,
            'installation_id':installation,'service_operation_id':operation,'result':result,
            'origin_current_session':data.get('origin_current_session',False)}
    except (ValueError,KeyError,TypeError,OverflowError):
        raise InstallationUnavailable('本地启用记录的范围、代次或完成凭据无法核对。') from None


class ActivationClient(ControlClient):
    def available(self,installation):
        catalog=self.catalog();feature=catalog.get('restore_control') or {}
        from pluginhost.deployment_protocol import restore_reference
        reference=restore_reference(feature.get('reference'))
        if ((catalog.get('completed_installation') or {}).get('id')!=_uuid(installation)
                and (reference or {}).get('installation_id')!=installation):
            raise InstallationUnavailable('本地启用目标与当前安装不匹配。')
        return feature.get('protocol')==1 and feature.get('asynchronous') is True and 'activate-local' in feature.get('actions',[])

    def _scope(self,installation,restore_id):
        installation=_uuid(installation);restore_id=_uuid(restore_id)
        if not self.available(installation):raise InstallationUnavailable('当前代理版本未开放本地启用。')
        return installation,restore_id

    def capability(self,restore_id,installation,**binding):
        installation,restore_id=self._scope(installation,restore_id)
        data=self._call('restore_activation_capability',{'restore_id':restore_id,'installation_id':installation,**_binding(binding)})
        if (not isinstance(data,dict) or data.get('installation_id')!=installation or data.get('restore_id')!=restore_id
                or type(data.get('protocol')) is not int or data['protocol']!=1 or data.get('asynchronous') is not True
                or type(data.get('supported')) is not bool or type(data.get('reconcile_supported')) is not bool
                or type(data.get('root_epoch')) is not int or data['root_epoch']<0
                or data.get('reason') not in ('','original_state_or_release_unavailable')):
            raise InstallationUnavailable('本地启用能力或原任务范围无法核对。')
        supported=data.get('application_supported',False);url=data.get('application_url','')
        if type(supported) is not bool or not isinstance(url,str):raise InstallationUnavailable('本地应用能力无法核对。')
        if url:url=Endpoint(url,allow_loopback_http=True).origin+'/'
        return {k:data[k] for k in ('supported','reconcile_supported','root_epoch','reason')} | {
            'application_supported':supported,'application_url':url}

    def latest(self,restore_id,installation,**binding):
        installation,restore_id=self._scope(installation,restore_id)
        data=self._call('restore_activation_latest',{'restore_id':restore_id,'installation_id':installation,**_binding(binding)})
        return activation_record(data,installation,restore_id) if data is not None else None

    def followup_latest(self,restore_id,installation,**binding):
        installation,restore_id=self._scope(installation,restore_id)
        data=self._call('restore_resume_latest',{'restore_id':restore_id,'installation_id':installation,**_binding(binding)})
        return followup_record(data,installation,restore_id) if data is not None else None

    def by_key(self,key,restore_id,installation,epoch,*,reconcile=False,application=False,**binding):
        installation,restore_id=self._scope(installation,restore_id)
        if type(epoch) is not int or epoch<1:raise ValueError('原启用代次无效。')
        if application and reconcile:raise ValueError('本地应用与启用查回是不同动作。')
        data=self._call('restore_resume_key' if reconcile or application else 'restore_activation_key',{'request_key':_request_key(key),**_binding(binding)})
        if data is None:return None
        if reconcile or application:
            result=followup_record(data,installation,restore_id,expected_epoch=epoch)
            if result['action']!=('start_local' if application else 'reconcile_activation'):raise InstallationUnavailable('原请求属于不同核对动作。')
            return result
        return activation_record(data,installation,restore_id,epoch)

    def activate(self,key,restore_id,installation,epoch,*,reconcile=False,application=False,**binding):
        installation,restore_id=self._scope(installation,restore_id)
        if type(epoch) is not int or epoch<1:raise ValueError('原启用代次无效。')
        capability=self.capability(restore_id,installation,**binding)
        if application and reconcile:raise ValueError('本地应用与启用查回是不同动作。')
        if capability['root_epoch']!=epoch or not capability['application_supported' if application else 'reconcile_supported' if reconcile else 'supported']:
            raise ValueError('原任务状态或代次已变化。')
        values={'installation_id':installation,'expected_epoch':epoch,'request_key':_request_key(key),**_binding(binding)}
        if application:
            data=self._call('restore_start_local_app',{**values,'id':restore_id,'confirmation':'START LOCAL APPLICATION ONLY'})
            result=followup_record(data,installation,restore_id,expected_epoch=epoch)
            if result['action']!='start_local':raise InstallationUnavailable('响应不是本次本地应用启动。')
            return result
        if reconcile:
            data=self._call('restore_reconcile_activation',{**values,'id':restore_id,'confirmation':'RECONCILE ORIGINAL ACTIVATION'})
            result=followup_record(data,installation,restore_id,expected_epoch=epoch)
            if result['action']!='reconcile_activation':raise InstallationUnavailable('响应不是本次启用结果核对。')
            return result
        return activation_record(self._call('restore_activate_local',{**values,'restore_id':restore_id,
            'confirmation':'ENABLE LOCAL USE ONLY'}),installation,restore_id,epoch)
