"""PC maintenance authorization using existing installation targets and RBAC."""
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_required
from django.db import DatabaseError,transaction
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.shortcuts import redirect,render
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods
from pluginhost.models import ServiceMaintenanceSession
from . import backups,views
from .authority import HostUpgradeBindings,_login
from .client import InstallationUnavailable,target
from .requests import authorize
from .recovery import _fields


@login_required
@never_cache
@require_http_methods(['GET','POST'])
@transaction.non_atomic_requests
@sensitive_post_parameters('token')
@sensitive_variables()
def panel(request,target_key):
    authorize(request.user)
    selected=target(target_key)
    labels={'target_changed':'原目标身份不匹配，等待配置核对','target_unavailable':'原目标暂不可达，后台将自动重试',
            'target_rejected':'原目标未确认撤权，保留原记录','invalid_response':'撤权响应尚未核验'}
    pending=[{'id':row.pk,'attempts':row.revoke_attempts,'due':row.revoke_after,
              'reason':labels.get(row.revoke_error,'已登记，等待后台处理')}
             for row in ServiceMaintenanceSession.objects.filter(actor_id=request.user.pk,target_key=target_key,
                 state='revoking').exclude(login_digest=_login(request)).order_by('pk')[:20]]
    common={'page_title':'升级维护授权','target':selected,'pending_revocations':pending,
            'back_url':reverse('console:system_service_install_setup',kwargs={'target_key':target_key})}
    try:
        selected,_,installation,hints=backups._current(request,target_key,allow_restore_reference=True)
    except InstallationUnavailable:
        return views._render(request,'upgrade_authority',common|{'authority_unavailable':True,
            'error':'原维护代理暂不可达；已保存的撤权待办继续保留并自动重试。'},status=503)
    bridge=HostUpgradeBindings(request,selected,installation,hints)
    error,status='',200
    if request.method=='POST':
        try:
            action=request.POST.get('action')
            _fields(request,('action','token') if action=='redeem' else ('action',))
            if action=='redeem':bridge.redeem(request.POST.get('token',''))
            elif action=='revoke':bridge.revoke()
            else:raise ValueError('维护动作无效。')
            return redirect('console:system_service_maintenance_authority',target_key=target_key)
        except InstallationUnavailable:
            error,status='目标维护代理暂不可达，操作尚未确认完成。请恢复连接后重试。',503
        except (ValueError,KeyError,TypeError):
            error,status='授权未完成。请核对凭据有效性；原撤销未完成时请先重试撤销。',400
    row=ServiceMaintenanceSession.objects.filter(**bridge.identity).first()
    return views._render(request,'upgrade_authority',common|{
        'grant_id':str(row.grant_id) if row and row.grant_id else '',
        'revocation_pending':bool(row and row.state=='revoking'),'error':error},status=status)


@method_decorator(transaction.non_atomic_requests,name='dispatch')
@method_decorator(never_cache,name='dispatch')
class MaintenanceLogoutView(auth_views.LogoutView):
    """Persist every target, then end local login without waiting for Root IO."""
    def post(self,request,*args,**kwargs):
        local_uncertain=False
        try:
            response=super().post(request,*args,**kwargs)
        except DatabaseError:
            request.session.clear();request.user=AnonymousUser()
            request._maintenance_logout_failed=True;local_uncertain=True
        if getattr(request,'_maintenance_logout_failed',False) or getattr(request,'_maintenance_logout_pending',False):
            response=render(request,'pluginhost/service_install/logout_pending.html',{
                'persist_failed':getattr(request,'_maintenance_logout_failed',False),
                'local_uncertain':local_uncertain},status=503 if getattr(request,'_maintenance_logout_failed',False) else 200)
            response.delete_cookie(settings.SESSION_COOKIE_NAME,path=settings.SESSION_COOKIE_PATH,
                domain=settings.SESSION_COOKIE_DOMAIN,samesite=settings.SESSION_COOKIE_SAMESITE)
        return response
