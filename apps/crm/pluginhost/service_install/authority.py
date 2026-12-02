"""Host ORM to target-side Root grants; distinct from business OAuth/login.

The host records pending exchange identity before RPC and fences it before
revocation. Remote IO happens outside host transactions. Unknown replies retain
enough identity to revoke on the target, without storing a credential.
"""
import hashlib
import re
import uuid

from django.contrib.auth.signals import user_logged_out
from django.db import DatabaseError,transaction
from django.dispatch import receiver
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables
from pluginhost.models import ServiceMaintenanceSession, ServiceMaintenanceTicket
from .client import ControlClient, InstallationUnavailable, target
from .requests import authorize, _no_outer_transaction


def _digest(value):
    return isinstance(value,str) and re.fullmatch('[a-f0-9]{64}',value) is not None


def _login(request):
    key=request.session.session_key
    if not isinstance(key,str) or len(key)<16:
        raise ValueError('部署维护登录不可用。')
    return salted_hmac('host-maintenance-login-v1',str(request.user.pk)+':'+key,algorithm='sha256').hexdigest()


class HostUpgradeBindings:
    def __init__(self,request,selected,installation,hints,*,client=None):
        authorize(request.user)
        _no_outer_transaction()
        if (not isinstance(hints,dict) or set(hints)!={'actor_digest','session_digest'}
                or any(not _digest(v) for v in hints.values())):
            raise ValueError('维护会话绑定无效。')
        self.request,self.selected=request,selected
        self.client=client or ControlClient(selected)
        self.hints={'actor_hint':hints['actor_digest'],'session_hint':hints['session_digest']}
        self.identity={'actor_id':request.user.pk,'target_key':selected.key,'target_instance':selected.instance_id,
                       'installation_id':uuid.UUID(str(installation)),'login_digest':_login(request)}
        self.session_key=request.session.session_key

    def _check(self):
        authorize(self.request.user)
        if (self.request.user.pk!=self.identity['actor_id'] or self.request.session.session_key!=self.session_key
                or not self.request.session.exists(self.session_key)):
            raise ValueError('原维护登录已经结束。')

    def _locked(self):
        row,_=ServiceMaintenanceSession.objects.get_or_create(**self.identity,defaults=self.hints)
        row=ServiceMaintenanceSession.objects.select_for_update().get(pk=row.pk)
        if any(getattr(row,key)!=value for key,value in self.hints.items()):
            raise ValueError('维护绑定已变化。')
        return row

    @sensitive_variables()
    def _call(self,action,**extra):
        return self.client._call('upgrade_authority_'+action,self.hints|extra)

    @staticmethod
    def _bound(value):
        if (not isinstance(value,dict) or not isinstance(value.get('grant_id'),str)
                or str(uuid.UUID(value['grant_id']))!=value['grant_id']
                or not all(_digest(value.get(k)) for k in ('actor_digest','session_digest','scope_hash'))):
            raise ValueError('Root维护响应不匹配。')
        return {k:value[k] for k in ('grant_id','actor_digest','session_digest')}

    def binding(self,*,write=False):
        self._check()
        row=ServiceMaintenanceSession.objects.filter(**self.identity).first()
        if write and row is not None and row.state!='open':
            raise ValueError('维护授权正在撤销或已经关闭，不能提交新操作。')
        if row is None or row.grant_id is None:
            return {'actor_digest':self.hints['actor_hint'],'session_digest':self.hints['session_hint']}
        return {'actor_digest':row.actor_digest,'session_digest':row.root_session_digest}

    @sensitive_variables()
    def redeem(self,token):
        _no_outer_transaction();self._check()
        if not isinstance(token,str) or not 40<=len(token)<=256:
            raise ValueError('维护凭据格式无效。')
        ticket_hash=hashlib.sha256(token.encode()).hexdigest()
        with transaction.atomic():
            row=self._locked()
            if row.state!='open':raise ValueError('原维护撤销尚未完成，请先重试撤销。')
            ticket=ServiceMaintenanceTicket.objects.filter(session=row,ticket_hash=ticket_hash).first()
            if ticket is not None and ticket.epoch!=row.epoch:
                raise ValueError('此待兑换凭据已被撤销，请取得新凭据。')
            if row.grant_id is not None and row.ticket_hash!=ticket_hash:
                raise ValueError('请先撤销当前授权，再兑换新凭据。')
            ServiceMaintenanceTicket.objects.get_or_create(session=row,ticket_hash=ticket_hash,defaults={'epoch':row.epoch})
            epoch,identity=row.epoch,row.pk
            current=str(row.grant_id) if row.grant_id is not None else None
        if current is not None:
            bound=self._bound(self._call('binding',grant_id=current))
            if bound['grant_id']!=current:raise ValueError('维护授权身份发生变化。')
            return {k:bound[k] for k in ('actor_digest','session_digest')}
        bound=self._bound(self._call('redeem',token=token))
        try:
            self._check()
            with transaction.atomic():
                row=ServiceMaintenanceSession.objects.select_for_update().get(pk=identity)
                if (row.epoch!=epoch or row.state!='open'
                        or row.grant_id is not None and str(row.grant_id)!=bound['grant_id']):
                    raise ValueError('兑换期间维护授权已经撤销或变化。')
                row.grant_id=bound['grant_id'];row.actor_digest=bound['actor_digest']
                row.root_session_digest=bound['session_digest'];row.ticket_hash=ticket_hash
                row.save(update_fields=['grant_id','actor_digest','root_session_digest','ticket_hash','updated_at'])
        except BaseException:
            self._call('revoke',grant_id=bound['grant_id'])
            raise
        return {k:bound[k] for k in ('actor_digest','session_digest')}

    def revoke(self,*,close=False):
        _no_outer_transaction()
        # Revocation may finish after login/role expiry; it cannot grant new
        # authority and is restricted to this stored exact actor/session/target.
        with transaction.atomic():
            row=self._locked()
            if row.state=='closed':return
            from .maintenance_revocations import enqueue_locked
            enqueue_locked(row,close=close)
        from .maintenance_revocations import process_maintenance_revocation
        result=process_maintenance_revocation(row.pk,client=self.client,selected=self.selected,force=True)
        if result['status']!='completed':
            raise InstallationUnavailable('维护授权撤销尚未确认；原记录保留，将在后台重试。')


def revoke_login(request):
    if request is None or not getattr(request.user,'is_authenticated',False) or not request.session.session_key:
        return
    from .maintenance_revocations import enqueue_logout
    return enqueue_logout(actor_id=request.user.pk,login_digest=_login(request))


@receiver(user_logged_out,dispatch_uid='siteos-maintenance-root-logout')
def _logged_out(sender,request,user,**kwargs):
    if request is None:return
    try:
        request._maintenance_logout_pending=bool(revoke_login(request))
    except (DatabaseError,ValueError):
        if request is not None:request._maintenance_logout_failed=True
        import logging
        logging.getLogger(__name__).error('maintenance_logout_persistence_failed')
