"""Host ORM sessions against actual Root grants, synthetic local RPC transport."""
from pathlib import Path
import sys
from types import SimpleNamespace
import uuid
from unittest.mock import Mock

from django.contrib.auth import get_user_model, logout
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.test import Client, RequestFactory, TransactionTestCase, override_settings
from pluginhost.service_install.client import target, InstallationUnavailable
from pluginhost.tests.test_service_install_client import AGENTS

ROOT=Path(__file__).resolve().parents[4]
sys.path[:0]=[str(ROOT),str(ROOT/'tests/service_deployment')]
import test_upgrade_authority as kernel


def delete_fixture_actor(actor_id):
    from django.db import connection
    if connection.vendor == 'sqlite':
        # The compatibility DB has no business tables. The ORM's user
        # deletion collector would query their missing reverse relations.
        if not getattr(settings, 'SITEOS_SERVICE_CONNECTOR_TEST', False):
            raise AssertionError('Synthetic test database required')
        with connection.cursor() as cursor:
            cursor.execute('DELETE FROM auth_user WHERE id = %s', [actor_id])
    else:
        get_user_model().objects.filter(pk=actor_id).delete()


@override_settings(SITEOS_SERVICE_INSTALL_AGENTS=AGENTS,SITEOS_PLUGIN_DEPLOYMENT_OPERATOR_GROUPS=())
class HostMaintenanceAuthorityTests(TransactionTestCase):
    tags = {'local_root_authority'}
    def _fixture_teardown(self):
        from django.contrib.sessions.models import Session
        from pluginhost.models import ServiceMaintenanceSession, ServiceMaintenanceTicket
        ServiceMaintenanceTicket.objects.filter(session__actor=self.actor).delete()
        ServiceMaintenanceSession.objects.filter(actor=self.actor).delete()
        cookie = self.client.cookies.get(settings.SESSION_COOKIE_NAME)
        keys = {self.owned_session_key, cookie.value if cookie else ''}
        Session.objects.filter(session_key__in=keys).delete()
        delete_fixture_actor(self.actor.pk)

    def setUp(self):
        from pluginhost.service_install.authority import HostUpgradeBindings
        self.cls=HostUpgradeBindings
        self.kernel=kernel.UpgradeAuthorityTests()
        self.kernel.setUp()
        self.addCleanup(self.kernel.doCleanups)
        self.actor=get_user_model().objects.create_user('maint-'+uuid.uuid4().hex,is_staff=True,is_superuser=True)
        self.client=Client()
        self.client.force_login(self.actor)
        self.request=RequestFactory().get('/')
        self.request.user=self.actor
        self.request.session=self.client.session
        self.owned_session_key=self.request.session.session_key
        self.hints={'actor_digest':'a'*64,'session_digest':'b'*64}
        self.installation=str(uuid.uuid4())
        def call(method,values):
            if method=='upgrade_authority_revoke_session':
                return self.kernel.authority.revoke_client_session(client_uid=1000,**values)
            action={'upgrade_authority_redeem':'redeem','upgrade_authority_binding':'binding',
                    'upgrade_authority_revoke':'revoke_client'}[method]
            return getattr(self.kernel.authority,action)(values.get('token',values.get('grant_id')),
                client_uid=1000,actor_hint=values['actor_hint'],session_hint=values['session_hint'])
        self.transport=SimpleNamespace(_call=Mock(side_effect=call),catalog=Mock(return_value={
            'instance_id':'owned-target','completed_installation':{'id':self.installation}}))
        self.bridge=self.cls(self.request,target('local'),self.installation,self.hints,client=self.transport)
        self.ticket=self.kernel.authority.issue(self.kernel.scope)

    def test_redeem_persists_without_raw_ticket_and_revoke_reaches_root(self):
        from pluginhost.models import ServiceMaintenanceSession,ServiceMaintenanceTicket
        bound=self.bridge.redeem(self.ticket['token'])
        restarted=self.cls(self.request,target('local'),self.installation,self.hints,client=self.transport)
        self.assertEqual(restarted.binding(),bound)
        self.kernel.require(bound)
        self.assertNotIn(self.ticket['token'],str(list(ServiceMaintenanceSession.objects.values())))
        self.assertNotIn(self.ticket['token'],str(list(ServiceMaintenanceTicket.objects.values())))
        self.bridge.revoke()
        with self.assertRaises(PermissionError):self.kernel.require(bound)
        self.assertEqual(self.bridge.binding(),self.hints)

    def test_rpc_loss_retains_pending_identity_and_revoke_uses_session_scope(self):
        original=self.transport._call.side_effect
        def call(method,values):
            result=original(method,values)
            if method=='upgrade_authority_redeem':raise InstallationUnavailable('lost')
            return result
        self.transport._call.side_effect=call
        with self.assertRaises(InstallationUnavailable):self.bridge.redeem(self.ticket['token'])
        self.bridge.revoke()
        with self.assertRaises(PermissionError):
            self.kernel.authority.redeem(self.ticket['token'],client_uid=1000,
                actor_hint='a'*64,session_hint='b'*64)

    def test_revoke_fences_old_exchange_and_new_ticket_survives_late_cleanup(self):
        original=self.transport._call.side_effect
        fresh=self.kernel.authority.issue(self.kernel.scope)
        newer=[]
        intercepted=False
        def call(method,values):
            nonlocal intercepted
            if method=='upgrade_authority_redeem' and not intercepted:
                intercepted=True
                self.bridge.revoke()
                with self.assertRaises(ValueError):self.bridge.redeem(self.ticket['token'])
                newer.append(self.bridge.redeem(fresh['token']))
            return original(method,values)
        self.transport._call.side_effect=call
        with self.assertRaises((ValueError,PermissionError)):self.bridge.redeem(self.ticket['token'])
        self.kernel.require(newer[0])

    def test_unavailable_revoke_stays_pending_and_prevents_new_exchange(self):
        from pluginhost.models import ServiceMaintenanceSession
        self.bridge.redeem(self.ticket['token'])
        self.transport._call.side_effect=InstallationUnavailable('offline')
        with self.assertRaises(InstallationUnavailable):self.bridge.revoke()
        self.assertEqual(ServiceMaintenanceSession.objects.get(actor=self.actor).state,'revoking')
        with self.assertRaises(ValueError):self.bridge.redeem(self.ticket['token'])
        with self.assertRaises(ValueError):self.bridge.binding(write=True)
        # History can retain the original identity without enabling new work.
        self.assertNotEqual(self.bridge.binding(),self.hints)

    def test_current_permission_required_even_after_grant_was_redeemed(self):
        self.bridge.redeem(self.ticket['token'])
        get_user_model().objects.filter(pk=self.actor.pk).update(is_active=False)
        with self.assertRaises(PermissionDenied):self.bridge.binding()

    def test_same_browser_logout_queues_root_revoke_after_session_flush(self):
        from unittest.mock import patch
        from pluginhost.service_install.maintenance_revocations import drain_maintenance_revocations
        bound=self.bridge.redeem(self.ticket['token'])
        logout(self.request)
        self.assertIsNone(self.request.session.session_key)
        with patch('pluginhost.service_install.maintenance_revocations.ControlClient',return_value=self.transport):
            drain_maintenance_revocations()
        with self.assertRaises(PermissionError):self.kernel.require(bound)

    def test_logout_failure_keeps_pending_record_after_local_login_ends(self):
        from unittest.mock import patch
        from pluginhost.service_install.maintenance_revocations import drain_maintenance_revocations
        from pluginhost.models import ServiceMaintenanceSession
        self.bridge.redeem(self.ticket['token'])
        self.transport._call.side_effect=InstallationUnavailable('offline')
        logout(self.request)
        with patch('pluginhost.service_install.maintenance_revocations.ControlClient',return_value=self.transport):
            self.assertEqual(drain_maintenance_revocations()['retained'],1)
        self.assertIsNone(self.request.session.session_key)
        self.assertEqual(ServiceMaintenanceSession.objects.get(actor=self.actor).state,'revoking')

    def _page_transport(self):
        import copy
        from pluginhost.tests.test_service_install_client import CATALOG
        from django.shortcuts import render
        from unittest.mock import patch
        catalog=copy.deepcopy(CATALOG)
        catalog['completed_installation']={'id':self.installation,'status':'succeeded','plan':{
            'instance_id':'owned-target','release_digest':'a'*64,'storage':{'program':'data'}}}
        original=self.transport._call.side_effect
        def call(method,values):
            return catalog if method=='catalog' else original(method,values)
        self.enterContext(patch('pluginhost.service_install.client.ControlClient._call',side_effect=call))
        self.enterContext(patch('pluginhost.service_install.views._render',side_effect=lambda request,name,values=None,status=200:
            render(request,'pluginhost/service_install/'+name+'.html',values or {},status=status)))

    def test_actual_host_authority_page_csrf_redeem_and_logout(self):
        from django.conf import settings
        self._page_transport()
        self.client=Client(enforce_csrf_checks=True)
        self.client.force_login(self.actor)
        url='/admin/system/plugins/services/local/maintenance/'
        page=self.client.get(url)
        self.assertEqual(page.status_code,200)
        self.assertContains(page,'升级维护授权')
        self.assertEqual(self.client.post(url,{'action':'redeem','token':self.ticket['token']}).status_code,403)
        csrf=self.client.cookies[settings.CSRF_COOKIE_NAME].value
        submitted=self.client.post(url,{'action':'redeem','token':self.ticket['token']},HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(submitted.status_code,302)
        page=self.client.get(url)
        self.assertContains(page,'已登记维护授权')
        self.assertNotContains(page,self.ticket['token'])
        result=self.client.post('/admin/logout/',{},HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(result.status_code,200)
        from pluginhost.service_install.maintenance_revocations import drain_maintenance_revocations
        from unittest.mock import patch
        with patch('pluginhost.service_install.maintenance_revocations.ControlClient',return_value=self.transport):
            drain_maintenance_revocations()
        with self.kernel.authority.store._write() as db:
            record=self.kernel.authority._read(db.execute('SELECT * FROM upgrade_authority_grant WHERE id=?',
                [self.ticket['id']]).fetchone())
        self.assertEqual(record['state'],'revoked')

    def test_actual_logout_reports_pending_after_login_ends_when_root_unavailable(self):
        from django.conf import settings
        self._page_transport()
        self.client=Client(enforce_csrf_checks=True)
        self.client.force_login(self.actor)
        url='/admin/system/plugins/services/local/maintenance/'
        self.client.get(url)
        csrf=self.client.cookies[settings.CSRF_COOKIE_NAME].value
        self.client.post(url,{'action':'redeem','token':self.ticket['token']},HTTP_X_CSRFTOKEN=csrf)
        from unittest.mock import patch
        with patch('pluginhost.service_install.authority.ControlClient._call',side_effect=InstallationUnavailable('private-canary')):
            result=self.client.post('/admin/logout/',{},HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(result.status_code,200)
        self.assertNotContains(result,'private-canary')
        self.assertFalse(self.client.session.get('_auth_user_id'))

    def test_django_exception_filter_redacts_nested_credential_frames(self):
        from django.views.debug import SafeExceptionReporterFilter
        self.transport._call.side_effect=RuntimeError('synthetic-private-failure')
        checked=0
        try:
            self.bridge.redeem(self.ticket['token'])
        except RuntimeError as error:
            trace=error.__traceback__
            while trace:
                frame=trace.tb_frame
                if frame.f_code.co_name in ('redeem','_call'):
                    values=SafeExceptionReporterFilter().get_traceback_frame_variables(self.request,frame)
                    self.assertFalse(any(self.ticket['token'] in str(value) for name,value in values))
                    checked+=1
                trace=trace.tb_next
        self.assertGreaterEqual(checked,2)

    def test_host_revoke_stops_claimed_worker_using_default_production_authorizer(self):
        import test_upgrade_authority_worker as worker_fixture
        worker=worker_fixture.UpgradeAuthorityWorkerTests()
        worker.setUp();self.addCleanup(worker.doCleanups)
        self.transport._call.side_effect=lambda method,values: worker.agent.dispatch(method,values,peer_uid=1000)
        with worker.queue.authority.store._write() as db:
            issued_scope=worker.queue.authority._read(db.execute('SELECT * FROM upgrade_authority_grant WHERE id=?',
                [worker.ticket['id']]).fetchone())['scope']
        ticket=worker.queue.authority.issue(issued_scope)
        worker.binding=self.bridge.redeem(ticket['token'])
        submitted=worker.submit()
        effect=Mock()
        def execute(execution):
            execution.begin()
            self.bridge.revoke()
            execution.intent('old_application',{'container_id':worker.v.base.container_id,'image_id':worker.v.base.image_id})
            effect('stop-original-application')
        worker.backend.execute.side_effect=execute
        result=worker.queue.run_next()
        self.assertEqual(result['id'],submitted['id'])
        self.assertEqual(result['status'],'needs_recovery')
        effect.assert_not_called()
