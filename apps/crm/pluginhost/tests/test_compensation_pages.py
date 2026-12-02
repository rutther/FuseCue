"""Main Django pages to actual Root compensation queue, synthetic native IO."""
import copy
import html
from pathlib import Path
import re
import sys
import uuid
from unittest.mock import patch
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.shortcuts import render
from django.test import Client,TransactionTestCase,override_settings
from pluginhost.service_install.client import InstallationUnavailable
from pluginhost.tests.test_service_install_client import AGENTS,CATALOG

ROOT=Path(__file__).resolve().parents[4]
sys.path[:0]=[str(ROOT),str(ROOT/'tests/service_deployment')]
from tools.service_deployer.agent import DeploymentAgent
from tools.service_deployer.upgrade_authority import UpgradeAuthority
import test_upgrade_workflow as workflow_fixture
import test_compensation_cleanup as cleanup_fixture


class _HostFixture:
    tags = {'local_root_authority'}
    published=False
    normal_published=False
    business_published=False

    def _fixture_teardown(self):self.assertTrue(settings.SITEOS_SERVICE_CONNECTOR_TEST)

    def setUp(self):
        if self.normal_published:
            import test_published_upgrade_cleanup as normal_fixture
            self.f=normal_fixture.PublishedUpgradeCleanupTests()
            self.f.setUp();self.addCleanup(self.f.doCleanups)
            self.q=self.f.q;self.q._published_cleanup=self.f.requests
            self.original,self.deployment=self.f.original,self.f.deployment
        elif self.published:
            if self.business_published:
                import test_compensation_business_restore as business_fixture
                self.business=business_fixture.CompensationBusinessRestoreTests('runTest')
                self.addCleanup(self.business.doCleanups);self.business.prepare()
                self.f=self.business.f
            else:
                self.f=cleanup_fixture.CompensationCleanupTests()
                self.f.setUp();self.addCleanup(self.f.doCleanups)
            self.q=self.f.q
            with self.q.store._write() as db:
                plan=self.q.compensations._plan(db,self.f.operation)
            self.original,self.deployment=plan['original_id'],plan['deployment_id']
        else:
            self.f=workflow_fixture.UpgradeWorkflowTests()
            self.f.setUp();self.addCleanup(self.f.doCleanups)
            self.q=self.f.q
            source=self.f.f.f.n.f
            self.original,self.deployment=source.failed['id'],source.deployment
        self.q.coordinator.storage.target_instance='owned-target'
        self.q.coordinator.storage.roots={}
        self.q.authority=UpgradeAuthority(self.q.coordinator)
        self.agent=DeploymentAgent(self.q.coordinator,{},upgrade_catalog=self.q.catalog)
        self.agent._application_upgrades=self.q
        if self.normal_published:pass
        elif self.published:self.agent._upgrade_cleanup_inspector=self.f.inspector
        else:self.agent._upgrade_workflow=self.f.workflow
        head=self.q.versions.head(self.deployment)
        self.installation=head['version']['installation_id']
        parent=self.q._record(self.original)
        self.ticket=self.q.authority.issue({'deployment_id':self.deployment,'head_fingerprint':head['fingerprint'],
            'source_release':head['version']['release_digest'],'target_release':parent['target_release'],
            'original_id':self.original,'actions':['inspect','continue','compensate','cleanup']+
                (['restore_business'] if self.business_published else [])})
        self.actor=get_user_model().objects.create_user('comp-'+uuid.uuid4().hex,is_staff=True,is_superuser=True)
        self.client=Client(enforce_csrf_checks=True);self.client.force_login(self.actor)
        self.calls=[];self.drop=''
        def call(method,values):
            self.calls.append((method,copy.deepcopy(values)))
            if method=='catalog':
                actual=self.agent.dispatch(method,values)
                result=copy.deepcopy(CATALOG)
                result['completed_installation']={'id':self.installation,'status':'succeeded',
                    'plan':{'instance_id':'owned-target','release_digest':'a'*64,'storage':{'program':'data'}}}
                for key in ('application_upgrade_review_control','application_upgrade_recovery_control',
                            'application_compensation_control','application_compensation_cleanup_control','application_upgrade_cleanup_control'):
                    result[key]=actual[key]
                return result
            result=self.agent.dispatch(method,values,peer_uid=1000) if method.startswith('upgrade_authority_') else self.agent.dispatch(method,values)
            if method==self.drop:
                self.drop=''
                raise InstallationUnavailable('private-canary')
            return result
        self.enterContext(patch('pluginhost.service_install.client.ControlClient._call',side_effect=call))
        self.enterContext(patch('pluginhost.service_install.views._render',side_effect=lambda request,name,values=None,status=200:
            render(request,'pluginhost/service_install/'+name+'.html',values or {},status=status)))
        authority='/admin/system/plugins/services/local/maintenance/'
        self.assertEqual(self.client.get(authority).status_code,200)
        self.assertEqual(self.post(authority,{'action':'redeem','token':self.ticket['token']}).status_code,302)
        self.original_url='/admin/system/plugins/services/local/applications/'+self.deployment+'/upgrades/'+self.original+'/'
        self.url=self.original_url+'compensation/'

    def post(self,path,values):
        return self.client.post(path,values,HTTP_X_CSRFTOKEN=self.client.cookies[settings.CSRF_COOKIE_NAME].value)

    def intent(self,kind):
        page=self.client.get(self.url);self.assertEqual(page.status_code,200)
        for raw in re.findall(r'name="intent" value="([^"]+)"',page.content.decode()):
            token=html.unescape(raw)
            if signing.loads(token,salt='host-compensation-intent-v1')['kind']==kind:return token
        self.fail('Missing main-system recovery action '+kind)


@override_settings(SITEOS_SERVICE_INSTALL_AGENTS=AGENTS,SITEOS_PLUGIN_DEPLOYMENT_OPERATOR_GROUPS=())
class HostCompensationPageTests(_HostFixture,TransactionTestCase):
    def test_prepare_and_authorize_share_root_operation_and_refresh_is_readonly(self):
        self.assertContains(self.client.get(self.original_url),'管理兼容代码恢复与收尾')
        self.assertEqual(self.post(self.url,{'intent':self.intent('propose'),'confirmed':'yes'}).status_code,302)
        self.assertEqual(self.post(self.url,{'intent':self.intent('authorize'),'confirmed':'yes'}).status_code,302)
        page=self.client.get(self.url);self.assertContains(page,'兼容代码恢复已排队')
        self.assertEqual(page['Refresh'],'5')
        self.assertEqual(self.f.f.f.starts,0)
        with self.q.store._write() as db:
            self.f.f.f.operation=db.execute('SELECT id FROM upgrade_compensation_operation WHERE original_id=?',[self.original]).fetchone()[0]
        self.assertEqual(self.f.workflow.run_next()['status'],'succeeded')
        self.assertContains(self.client.get(self.url),'兼容版本已发布，目标尚未开放收尾')
        self.assertEqual(self.q._record(self.original)['status'],'needs_recovery')

    def test_lost_authorize_reply_and_unknown_fields_never_duplicate_grants(self):
        self.post(self.url,{'intent':self.intent('propose'),'confirmed':'yes'})
        token=self.intent('authorize')
        self.assertEqual(self.client.post(self.url,{'intent':token,'confirmed':'yes'}).status_code,403)
        self.assertEqual(self.post(self.url,{'intent':token,'confirmed':'yes','command':'arbitrary'}).status_code,400)
        self.drop='application_compensation_authorize'
        self.assertEqual(self.post(self.url,{'intent':token,'confirmed':'yes'}).status_code,503)
        self.assertEqual(self.post(self.url,{'intent':token,'confirmed':'yes'}).status_code,302)
        with self.q.store._write() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM upgrade_compensation_grant').fetchone()[0],1)

    def test_current_deployment_permission_is_required_for_page_and_submit(self):
        token=self.intent('propose')
        get_user_model().objects.filter(pk=self.actor.pk).update(is_superuser=False)
        self.assertEqual(self.client.get(self.url).status_code,403)
        self.assertEqual(self.post(self.url,{'intent':token,'confirmed':'yes'}).status_code,403)


@override_settings(SITEOS_SERVICE_INSTALL_AGENTS=AGENTS,SITEOS_PLUGIN_DEPLOYMENT_OPERATOR_GROUPS=())
class HostCompensationCleanupPageTests(_HostFixture,TransactionTestCase):
    published=True

    def test_published_cleanup_queues_and_root_worker_releases_only_original_manifest(self):
        token=self.intent('cleanup')
        self.assertEqual(self.post(self.url,{'intent':token,'confirmed':'yes'}).status_code,302)
        self.assertContains(self.client.get(self.url),'恢复收尾已排队')
        self.assertEqual(self.agent.run_next()['status'],'succeeded')
        self.assertContains(self.client.get(self.url),'兼容版本发布与收尾已完成')
        self.f.unchanged()
        self.assertEqual(self.q.coordinator.capacity.summary()['active_operations'],0)


@override_settings(SITEOS_SERVICE_INSTALL_AGENTS=AGENTS,SITEOS_PLUGIN_DEPLOYMENT_OPERATOR_GROUPS=())
class HostCompensationBusinessPageTests(_HostFixture,TransactionTestCase):
    published=True
    business_published=True

    def test_current_business_action_is_explicit_and_real_worker_restores_before_finishing(self):
        page=self.client.get(self.url)
        self.assertContains(page,'兼容版本已发布，原业务待恢复')
        self.assertContains(page,'恢复业务并收尾')
        self.assertContains(page,'确认恢复原业务开关并完成收尾')
        self.assertFalse(self.business.restored)
        token=self.intent('cleanup')
        self.assertEqual(self.post(self.url,{'intent':token,'confirmed':'yes'}).status_code,302)
        self.assertFalse(self.business.restored)
        self.assertEqual(self.agent.run_next()['status'],'succeeded')
        self.assertTrue(self.business.restored);self.assertEqual(self.business.business_calls,['restore'])
        self.assertContains(self.client.get(self.url),'兼容版本发布与收尾已完成')
        self.assertEqual(self.q.coordinator.capacity.summary()['active_operations'],0)
        self.f.unchanged()
