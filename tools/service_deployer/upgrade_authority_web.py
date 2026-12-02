"""Upgrade-only maintenance binding. Generic install/restore login is unchanged."""
from django.conf import settings
from django.shortcuts import render, redirect
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from . import web
from .agent_rpc import AgentUnavailable
from .recovery_web import _binding as identity_hints, _fields
from .upgrade_access import InstallerUpgradeBindings


def bridge():
    return InstallerUpgradeBindings(web._runtime.access, web._runtime.agent_client)


def _login(request):
    return request.COOKIES.get(settings.INSTALLER_SESSION_COOKIE_NAME)


def _hints(request):
    hints = identity_hints(request)
    return {'actor_hint':hints['actor_digest'], 'session_hint':hints['session_digest']}


def binding(request):
    # Read identities are stable for task history. The Root queue performs
    # actual write authorization and its worker checks again before effects.
    return bridge().binding(_login(request),_hints(request),write=request.method=='POST')


@web.guarded
@require_http_methods(['GET','POST'])
@sensitive_post_parameters('token')
def panel(request):
    error, status = '', 200
    access = bridge()
    if request.method == 'POST':
        try:
            action = request.POST.get('action')
            _fields(request, ('action','token') if action == 'redeem' else ('action',))
            if action == 'redeem':
                access.redeem(_login(request),_hints(request),request.POST.get('token',''))
            elif action == 'revoke':
                access.revoke(_login(request))
            else:
                raise ValueError('维护动作无效。')
            return redirect('/maintenance/upgrades/')
        except AgentUnavailable:
            error, status = '维护代理暂时不可达，尚未确认操作完成。请恢复连接后重试。', 503
        except (ValueError,PermissionError,KeyError,TypeError):
            error, status = '授权未完成。请核对凭据是否有效；更换凭据前先撤销当前授权。', 400
    with access.store._write() as db:
        row = db.execute('SELECT grant_id FROM installer_upgrade_binding WHERE login_hash=?',
                         [access._login(_login(request))]).fetchone()
        pending = db.execute('SELECT 1 FROM installer_upgrade_revoking WHERE login_hash=?',
                             [access._login(_login(request))]).fetchone()
    return render(request,'installer/upgrade_authority.html',
        {'error':error,'grant_id':row['grant_id'] if row else '', 'revocation_pending':bool(pending)},status=status)
