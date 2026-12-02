"""Actual logout/session state and native Root grants, isolated DB only."""
from datetime import timedelta
import uuid
from unittest.mock import patch
from django.contrib.auth import logout
from django.db import DatabaseError
from django.test import Client,TransactionTestCase,override_settings
from pluginhost.models import ServiceMaintenanceSession
from pluginhost.service_install.client import InstallationUnavailable,target
from pluginhost.tests.test_service_install_client import AGENTS
from pluginhost.tests import test_maintenance_authority as existing

@override_settings(SITEOS_SERVICE_INSTALL_AGENTS=AGENTS,SITEOS_PLUGIN_DEPLOYMENT_OPERATOR_GROUPS=())
class MaintenanceLogoutRetryTests(TransactionTestCase):
    tags = {'local_root_authority'}
    def setUp(self):
        existing.HostMaintenanceAuthorityTests.setUp(self)
        self.owned_session_key=self.request.session.session_key

    _page_transport=existing.HostMaintenanceAuthorityTests._page_transport

    _fixture_teardown = existing.HostMaintenanceAuthorityTests._fixture_teardown

    def test_logout_ends_login_and_marks_all_targets_without_remote_io(self):
        bound=self.bridge.redeem(self.ticket['token'])
        first=ServiceMaintenanceSession.objects.get(actor=self.actor)
        ServiceMaintenanceSession.objects.create(actor=self.actor,target_key='other',target_instance='other-original',
            installation_id=uuid.uuid4(),login_digest=first.login_digest,actor_hint='c'*64,session_hint='d'*64)
        with patch('pluginhost.service_install.authority.ControlClient') as remote:
            logout(self.request)
        remote.assert_not_called()
        self.assertIsNone(self.request.session.session_key)
        rows=list(ServiceMaintenanceSession.objects.filter(actor=self.actor))
        self.assertEqual(len(rows),2)
        self.assertTrue(all(row.state=='revoking' and row.revoke_close for row in rows))
        self.kernel.require(bound)  # Remote revocation is not falsely reported complete.

    def test_restart_safe_retry_after_local_session_is_gone(self):
        from pluginhost.service_install.maintenance_revocations import drain_maintenance_revocations
        bound=self.bridge.redeem(self.ticket['token']);logout(self.request)
        original=self.transport._call.side_effect
        self.transport._call.side_effect=InstallationUnavailable('private-canary')
        with patch('pluginhost.service_install.maintenance_revocations.ControlClient',return_value=self.transport):
            first=drain_maintenance_revocations();self.assertEqual(first['retained'],1)
            row=ServiceMaintenanceSession.objects.get(actor=self.actor)
            self.assertEqual(row.state,'revoking');self.assertGreater(row.revoke_attempts,0)
            calls=self.transport._call.call_count
            drain_maintenance_revocations();self.assertEqual(self.transport._call.call_count,calls)
            self.transport._call.side_effect=original
            drain_maintenance_revocations(now=row.revoke_after+timedelta(seconds=1))
        row.refresh_from_db();self.assertEqual(row.state,'closed')
        self.assertIsNone(self.request.session.session_key)
        with self.assertRaises(PermissionError):self.kernel.require(bound)

    def test_replacement_installation_is_never_used_for_old_revocation(self):
        from pluginhost.service_install.maintenance_revocations import drain_maintenance_revocations
        self.bridge.redeem(self.ticket['token']);logout(self.request)
        self.transport.catalog.return_value={'instance_id':'owned-target','completed_installation':{'id':str(uuid.uuid4())}}
        self.transport._call.reset_mock()
        with patch('pluginhost.service_install.maintenance_revocations.ControlClient',return_value=self.transport):
            result=drain_maintenance_revocations()
        self.assertEqual(result['retained'],1);self.transport._call.assert_not_called()
        row=ServiceMaintenanceSession.objects.get(actor=self.actor)
        self.assertEqual(row.state,'revoking');self.assertEqual(row.revoke_error,'target_changed')

    def test_old_login_retry_does_not_revoke_new_login_grant(self):
        from pluginhost.service_install.maintenance_revocations import drain_maintenance_revocations
        old=self.bridge.redeem(self.ticket['token']);logout(self.request)
        self.client.force_login(self.actor)
        from django.test import RequestFactory
        request=RequestFactory().get('/');request.user=self.actor;request.session=self.client.session
        newer=self.cls(request,target('local'),self.installation,{'actor_digest':'a'*64,'session_digest':'e'*64},client=self.transport)
        ticket=self.kernel.authority.issue(self.kernel.scope);fresh=newer.redeem(ticket['token'])
        with patch('pluginhost.service_install.maintenance_revocations.ControlClient',return_value=self.transport):
            drain_maintenance_revocations()
        with self.assertRaises(PermissionError):self.kernel.require(old)
        self.kernel.require(fresh)

    def test_actual_logout_reports_pending_after_local_authentication_ends(self):
        self._page_transport();self.client=Client(enforce_csrf_checks=True);self.client.force_login(self.actor)
        url='/admin/system/plugins/services/local/maintenance/';self.client.get(url)
        from django.conf import settings
        csrf=self.client.cookies[settings.CSRF_COOKIE_NAME].value
        self.client.post(url,{'action':'redeem','token':self.ticket['token']},HTTP_X_CSRFTOKEN=csrf)
        with patch('pluginhost.service_install.authority.ControlClient._call',side_effect=InstallationUnavailable('private-canary')):
            response=self.client.post('/admin/logout/',{},HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(response.status_code,200);self.assertContains(response,'已退出后台')
        self.assertContains(response,'后台');self.assertNotContains(response,'private-canary')
        self.assertFalse(self.client.session.get('_auth_user_id'))

    def test_persistence_failure_is_not_reported_as_remote_revocation(self):
        self._page_transport();self.client.force_login(self.actor)
        with patch('pluginhost.service_install.authority.revoke_login',side_effect=DatabaseError('private-canary')):
            response=self.client.post('/admin/logout/')
        self.assertEqual(response.status_code,503)
        self.assertNotContains(response,'private-canary',status_code=503)
        self.assertContains(response,'未确认',status_code=503)
        self.assertFalse(self.client.session.get('_auth_user_id'))

    def test_first_unavailable_target_does_not_skip_another_target(self):
        from pluginhost.service_install.maintenance_revocations import drain_maintenance_revocations
        from types import SimpleNamespace
        from unittest.mock import Mock
        old=self.bridge.redeem(self.ticket['token'])
        with override_settings(SITEOS_SERVICE_INSTALL_AGENTS={**AGENTS,'other':dict(AGENTS['local'])}):
            other=self.cls(self.request,target('other'),self.installation,
                {'actor_digest':'c'*64,'session_digest':'d'*64},client=self.transport)
            ticket=self.kernel.authority.issue(self.kernel.scope);second=other.redeem(ticket['token'])
            logout(self.request)
            unavailable=SimpleNamespace(catalog=Mock(side_effect=InstallationUnavailable('offline')))
            with patch('pluginhost.service_install.maintenance_revocations.ControlClient',
                       side_effect=lambda selected: unavailable if selected.key=='local' else self.transport):
                result=drain_maintenance_revocations()
        self.assertEqual((result['retained'],result['completed']),(1,1))
        self.kernel.require(old)
        with self.assertRaises(PermissionError):self.kernel.require(second)

    def test_late_manual_revoke_reply_cannot_reopen_logout_epoch(self):
        from pluginhost.service_install.maintenance_revocations import drain_maintenance_revocations
        self.bridge.redeem(self.ticket['token']);original=self.transport._call.side_effect
        triggered=False
        def call(method,values):
            nonlocal triggered
            if method=='upgrade_authority_revoke_session' and not triggered:
                triggered=True;logout(self.request)
            return original(method,values)
        self.transport._call.side_effect=call
        with self.assertRaises(InstallationUnavailable):self.bridge.revoke()
        row=ServiceMaintenanceSession.objects.get(actor=self.actor)
        self.assertEqual(row.state,'revoking');self.assertTrue(row.revoke_close)
        with patch('pluginhost.service_install.maintenance_revocations.ControlClient',return_value=self.transport):
            drain_maintenance_revocations()
        row.refresh_from_db();self.assertEqual(row.state,'closed')

    def test_session_store_failure_clears_cookie_and_reports_remaining_risk(self):
        from django.conf import settings
        self.bridge.redeem(self.ticket['token'])
        with patch('django.contrib.sessions.backends.db.SessionStore.delete',side_effect=DatabaseError('private-canary')):
            response=self.client.post('/admin/logout/')
        self.assertEqual(response.status_code,503)
        self.assertContains(response,'服务器状态未确认',status_code=503)
        self.assertNotContains(response,'private-canary',status_code=503)
        self.assertEqual(response.cookies[settings.SESSION_COOKIE_NAME].value,'')

    def test_additive_schema_accepts_old_orm_and_preserves_pending_metadata(self):
        from django.db import connection
        from django.db.migrations.loader import MigrationLoader
        historical=MigrationLoader(connection).project_state([
            ('pluginhost','0011_servicemaintenancesession_servicemaintenanceticket_and_more')]).apps
        OldSession=historical.get_model('pluginhost','ServiceMaintenanceSession')
        old=OldSession.objects.create(actor_id=self.actor.pk,target_key='local',target_instance='owned-target',
            installation_id=self.installation,login_digest='f'*64,actor_hint='a'*64,session_hint='b'*64)
        row=ServiceMaintenanceSession.objects.get(pk=old.pk)
        self.assertEqual((row.revoke_close,row.revoke_attempts,row.revoke_error),(False,0,''))
        row.state='revoking';row.revoke_close=True;row.revoke_attempts=2
        row.save(update_fields=['state','revoke_close','revoke_attempts'])
        OldSession.objects.filter(pk=old.pk).update(epoch=3)
        row.refresh_from_db()
        self.assertEqual((row.epoch,row.state,row.revoke_close,row.revoke_attempts),(3,'revoking',True,2))

    def test_new_login_can_read_own_pending_revocation_while_root_is_offline(self):
        from django.contrib.auth import get_user_model
        self._page_transport();self.client.force_login(self.actor)
        url='/admin/system/plugins/services/local/maintenance/';self.client.get(url)
        self.client.post(url,{'action':'redeem','token':self.ticket['token']})
        self.client.post('/admin/logout/');self.client.force_login(self.actor)
        with patch('pluginhost.service_install.client.ControlClient._call',side_effect=InstallationUnavailable('private-canary')):
            response=self.client.get(url)
            self.assertEqual(response.status_code,503)
            self.assertContains(response,'原登录的撤权待办',status_code=503)
            self.assertNotContains(response,'private-canary',status_code=503)
            self.assertNotContains(response,self.ticket['token'],status_code=503)
            other=get_user_model().objects.create_user('other-'+uuid.uuid4().hex,is_staff=True,is_superuser=True)
            self.addCleanup(existing.delete_fixture_actor, other.pk)
            self.client.force_login(other);foreign=self.client.get(url)
            self.assertNotContains(foreign,'原登录的撤权待办',status_code=503)

    def test_maintenance_command_never_drains_business_oauth_tokens(self):
        import io,json
        from django.core.management import call_command
        bound=self.bridge.redeem(self.ticket['token']);logout(self.request);output=io.StringIO()
        with (patch('pluginhost.management.commands.service_connection_worker.drain_revocations',
                    side_effect=AssertionError('Business OAuth must not run in maintenance mode')),
              patch('pluginhost.service_install.maintenance_revocations.ControlClient',return_value=self.transport)):
            call_command('service_connection_worker',once=True,maintenance_only=True,stdout=output)
        self.assertEqual(json.loads(output.getvalue())['completed'],1)
        with self.assertRaises(PermissionError):self.kernel.require(bound)
