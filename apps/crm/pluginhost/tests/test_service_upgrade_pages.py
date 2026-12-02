"""Real host login/CSRF/views over a synthetic public peer, no native IO."""
import copy
import html
import re
import time
import uuid
from unittest.mock import patch
from django.conf import settings
from django.contrib.auth import get_user_model
from django.shortcuts import render
from django.test import Client,TransactionTestCase,override_settings
from pluginhost.service_install.client import InstallationUnavailable,ControlClient,target
from pluginhost.tests.test_service_install_client import AGENTS,CATALOG


@override_settings(SITEOS_SERVICE_INSTALL_AGENTS=AGENTS,SITEOS_PLUGIN_DEPLOYMENT_OPERATOR_GROUPS=())
class ServiceUpgradePageTests(TransactionTestCase):
    def _fixture_teardown(self):self.assertTrue(settings.SITEOS_SERVICE_CONNECTOR_TEST)

    def setUp(self):
        self.actor=get_user_model().objects.create_user('upgrade-'+uuid.uuid4().hex,is_staff=True,is_superuser=True)
        self.client=Client(enforce_csrf_checks=True);self.client.force_login(self.actor)
        self.catalog=copy.deepcopy(CATALOG)
        self.catalog['completed_installation']={'id':str(uuid.uuid4()),'status':'succeeded',
            'plan':{'instance_id':'owned-target','release_digest':'a'*64,'storage':{'program':'data'}}}
        self.catalog['application_upgrade_review_control']={'protocol':1,'asynchronous':True,'configured':True}
        self.deployment='owned.restored-01';self.identity=str(uuid.uuid4());self.review=None;self.key=None;self.drop=False;self.calls=[]
        self.recovery=None;self.recovery_key=None
        self.retry_request=None;self.retry_key=None
        self.parent={'id':self.identity,'deployment_id':self.deployment,'target_release':'a'*64,'expected_head':'b'*64,
            'mode':'upgrade','reverts':None,'status':'needs_recovery','epoch':2,'root_epoch':4,
            'created_at':time.time(),'updated_at':time.time(),'result':None,'origin_current_session':False}
        self.base='/admin/system/plugins/services/local/applications/'+self.deployment+'/upgrades/'
        self.detail=self.base+self.identity+'/';self.submit=self.detail+'review/'
        def content(request,template,values=None,*,status=200):
            return render(request,'pluginhost/service_install/'+template+'.html',values or {},status=status)
        self.enterContext(patch('pluginhost.service_install.views._render',side_effect=content))
        self.enterContext(patch('pluginhost.service_install.client.Client')).return_value.call.side_effect=self.call

    def call(self,method,values):
        self.calls.append((method,dict(values)))
        if method=='catalog':return copy.deepcopy(self.catalog)
        if method=='application_upgrade_catalog':return {'deployment_id':self.deployment,'supported':False,
            'current_release':self.parent['target_release'] if self.parent['status']=='succeeded' else 'b'*64,
            'expected_head':'b'*64,'current_version':'0.1.26' if self.parent['status']=='succeeded' else '0.1.24',
            'maintenance_pending':self.parent.get('maintenance_pending',False),'versions':[]}
        if method=='application_upgrade_records':return {'deployment_id':self.deployment,'items':[copy.deepcopy(self.parent)],'next_cursor':None}
        if method=='application_upgrade_record':
            return copy.deepcopy(self.retry_request if self.retry_request and values['id']==self.retry_request['id'] else self.parent)
        if method=='application_upgrade_retry_capability':
            return {'id':self.identity,'deployment_id':self.deployment,'asynchronous':True,
                'supported':self.retry_request is None,'reason':'available' if self.retry_request is None else 'successor_exists',
                'expected_epoch':self.parent['epoch'] if self.retry_request is None else None,
                'successor_id':self.retry_request['id'] if self.retry_request else None,
                'target_release':self.parent['target_release'],'expected_head':self.parent['expected_head']}
        if method=='application_upgrade_key':
            return copy.deepcopy(self.retry_request) if values['request_key']==self.retry_key else None
        if method=='application_upgrade_retry':
            self.assertEqual((values['retry_of'],values['expected_retry_epoch']),(self.identity,self.parent['epoch']))
            self.retry_key=values['request_key']
            self.retry_request={**self.parent,'id':str(uuid.uuid4()),'status':'queued','phase':'queued','epoch':0,
                'operation_id':self.identity,'previous_attempt_id':self.identity,'attempt_number':2}
            if self.drop:self.drop=False;raise InstallationUnavailable('private-retry-canary')
            return copy.deepcopy(self.retry_request)
        if method=='application_upgrade_review_latest':return copy.deepcopy(self.review)
        if method=='application_upgrade_review_capability':return {'supported':not bool(self.catalog.get('application_upgrade_recovery_control')),'asynchronous':True,
            'action':'inspect-and-finish-unexecuted','expected_epoch':2}
        if method=='application_upgrade_recovery_latest':return copy.deepcopy(self.recovery)
        if method=='application_upgrade_recovery_capability':return {'supported':self.parent['status']=='needs_recovery','asynchronous':True,
            'actions':['inspect-original','continue-original'],'expected_epoch':2}
        if method=='application_upgrade_recovery_key':return copy.deepcopy(self.recovery) if values['request_key']==self.recovery_key else None
        if method=='application_upgrade_recovery_submit':
            self.recovery_key=values['request_key'];self.recovery={'id':str(uuid.uuid4()),'upgrade_id':self.identity,
                'deployment_id':self.deployment,'expected_epoch':2,'expected_head':'b'*64,'maintenance_epoch':4,
                'action':values['action'],'epoch':0,'status':'queued','origin_current_session':True,
                'created_at':time.time(),'updated_at':time.time(),'expires_at':time.time()+300,'result':None}
            if self.drop:self.drop=False;raise InstallationUnavailable('private-peer-canary')
            return copy.deepcopy(self.recovery)
        if method=='application_upgrade_review_key':return copy.deepcopy(self.review) if values['request_key']==self.key else None
        if method=='application_upgrade_review_submit':
            self.key=values['request_key'];self.review={'id':str(uuid.uuid4()),'upgrade_id':self.identity,
                'deployment_id':self.deployment,'expected_epoch':2,'epoch':0,'status':'queued','origin_current_session':True,
                'created_at':time.time(),'updated_at':time.time(),'expires_at':time.time()+300,'result':None}
            if self.drop:self.drop=False;raise InstallationUnavailable('private-peer-canary')
            return copy.deepcopy(self.review)
        raise AssertionError(method)

    def intent(self):
        page=self.client.get(self.detail);self.assertEqual(page.status_code,200)
        match=re.search(r'name="intent" value="([^"]+)"',page.content.decode());self.assertIsNotNone(match)
        return html.unescape(match.group(1))

    def post(self,values):return self.client.post(self.submit,values,HTTP_X_CSRFTOKEN=self.client.cookies[settings.CSRF_COOKIE_NAME].value)

    def test_history_readonly_queue_refresh_and_relogin_keep_original_records(self):
        page=self.client.get(self.base);self.assertEqual(page.status_code,200);self.assertContains(page,'0.1.24')
        intent=self.intent();self.assertFalse(any(m.endswith('_submit') for m,v in self.calls))
        self.assertEqual(self.post({'intent':intent,'confirmed':'yes'}).status_code,302)
        page=self.client.get(self.detail);self.assertContains(page,'核对已排队');self.assertNotContains(page,'name="confirmed"')
        self.assertEqual(page.get('Refresh'),'5')
        self.client.get(self.detail);self.client.logout();self.client.force_login(self.actor)
        self.assertContains(self.client.get(self.detail),'核对已排队')
        self.assertEqual(sum(m.endswith('_submit') for m,v in self.calls),1)
        result={'id':self.identity,'status':'not_executed','head_fingerprint':'b'*64,
            'guard':{'head_fingerprint':'b'*64,'maintenance_id':str(uuid.uuid4()),'maintenance_epoch':5}}
        self.parent.update(status='not_executed',result=result,epoch=3);self.review.update(status='succeeded',result=result,epoch=1)
        self.assertContains(self.client.get(self.detail),'已确认原升级未执行')

    def test_prepared_abort_history_and_detail_keep_distinct_status_without_requeue_form(self):
        self.parent.update(status='aborted',epoch=3,result={'id':self.identity,'status':'aborted',
            'head_fingerprint':'b'*64,'guard':{'head_fingerprint':'b'*64,'maintenance_id':None,'maintenance_epoch':5}})
        self.assertContains(self.client.get(self.base),'未切换准备已结束')
        detail=self.client.get(self.detail)
        self.assertContains(detail,'原失败记录、备份和子任务继续保留')
        self.assertNotContains(detail,'name="confirmed"')
        self.assertFalse(any(m.endswith('_submit') for m,v in self.calls))

    def test_linked_attempt_page_keeps_a_readonly_link_to_the_original_operation(self):
        original=str(uuid.uuid4())
        self.parent.update(operation_id=original,previous_attempt_id=original,attempt_number=2)
        page=self.client.get(self.detail)
        self.assertContains(page,'第 2 次尝试')
        self.assertContains(page,'原失败记录仍保留')
        self.assertContains(page,'href="'+self.base+original+'/"')
        self.assertFalse(any(m.endswith('_submit') for m,v in self.calls))

    def enable_preflight_retry(self):
        self.catalog['application_upgrade_retry_control']={'protocol':1,'asynchronous':True,'configured':True}
        self.parent.update(status='failed',phase='preflight_failed',root_epoch=None)

    def test_retry_form_lost_reply_keeps_one_new_attempt_and_original_failure(self):
        self.enable_preflight_retry();before=copy.deepcopy(self.parent)
        page=self.client.get(self.detail);self.assertContains(page,'重新尝试升级')
        self.assertContains(page,'新尝试如何处理');self.assertNotContains(page,'核对不会重新提交升级')
        token=self.intent();path=self.detail+'retry/';self.drop=True
        data={'intent':token,'confirmed':'yes'}
        first=self.client.post(path,data,HTTP_X_CSRFTOKEN=self.client.cookies[settings.CSRF_COOKIE_NAME].value)
        self.assertEqual(first.status_code,503);self.assertNotContains(first,'private-retry-canary',status_code=503)
        self.assertContains(first,html.escape(token,quote=True),status_code=503)
        repeated=self.client.post(path,data,HTTP_X_CSRFTOKEN=self.client.cookies[settings.CSRF_COOKIE_NAME].value)
        self.assertEqual(repeated.status_code,302)
        child_url=self.base+self.retry_request['id']+'/'
        self.assertEqual(repeated['Location'],child_url)
        self.assertContains(self.client.get(child_url),'第 2 次尝试')
        self.assertContains(self.client.get(self.detail),'查看后续尝试')
        self.assertEqual(before,self.parent)
        self.assertEqual(sum(m=='application_upgrade_retry' for m,v in self.calls),1)

    def test_retry_requires_csrf_confirmation_signed_scope_and_exact_fields(self):
        self.enable_preflight_retry();token=self.intent();path=self.detail+'retry/'
        self.assertEqual(self.client.post(path,{'intent':token,'confirmed':'yes'}).status_code,403)
        for data in ({'intent':token},{'intent':'bad','confirmed':'yes'},
                {'intent':token,'confirmed':'yes','command':'untrusted'}):
            response=self.client.post(path,data,HTTP_X_CSRFTOKEN=self.client.cookies[settings.CSRF_COOKIE_NAME].value)
            self.assertEqual(response.status_code,400)
        self.assertIsNone(self.retry_request)

    def test_retry_catalog_metadata_is_preserved_with_exact_types(self):
        self.enable_preflight_retry();client=ControlClient(target('local'))
        self.assertTrue(client.catalog()['application_upgrade_retry_control']['configured'])
        for value in ({'protocol':True,'asynchronous':True,'configured':True},
                {'protocol':1,'asynchronous':'yes','configured':True},
                {'protocol':1,'asynchronous':True,'configured':1}):
            self.catalog['application_upgrade_retry_control']=value
            with self.subTest(value=value),self.assertRaises(InstallationUnavailable):client.catalog()

    def test_lost_submit_reply_reuses_same_signed_intent_and_never_requeues(self):
        intent=self.intent();self.drop=True
        first=self.post({'intent':intent,'confirmed':'yes'});self.assertEqual(first.status_code,503)
        self.assertContains(first,html.escape(intent,quote=True),status_code=503);self.assertNotContains(first,'private-peer-canary',status_code=503)
        self.assertEqual(self.post({'intent':intent,'confirmed':'yes'}).status_code,302)
        self.assertEqual(sum(m.endswith('_submit') for m,v in self.calls),1)

    def test_csrf_confirmation_fields_cross_scope_session_and_revoked_operator(self):
        intent=self.intent()
        self.assertEqual(self.client.post(self.submit,{'intent':intent,'confirmed':'yes'}).status_code,403)
        self.assertEqual(self.post({'intent':intent}).status_code,400)
        self.assertEqual(self.post({'intent':intent,'confirmed':'yes','image':'forbidden'}).status_code,400)
        other=self.submit.replace(self.deployment,'other')
        self.assertEqual(self.client.post(other,{'intent':intent,'confirmed':'yes'},HTTP_X_CSRFTOKEN=self.client.cookies[settings.CSRF_COOKIE_NAME].value).status_code,400)
        self.client.logout();self.client.force_login(self.actor);self.client.get(self.detail)
        self.assertEqual(self.post({'intent':intent,'confirmed':'yes'}).status_code,400)
        self.calls.clear();get_user_model().objects.filter(pk=self.actor.pk).update(is_superuser=False)
        self.assertEqual(self.client.get(self.detail).status_code,403);self.assertEqual(self.calls,[])

    def test_old_peer_metadata_never_receives_new_rpc(self):
        self.catalog.pop('application_upgrade_review_control')
        page=self.client.get(self.detail);self.assertEqual(page.status_code,503)
        self.assertFalse(any(m.startswith('application_upgrade') for m,v in self.calls))
        self.assertNotContains(page,'name="confirmed"',status_code=503)

    def test_published_maintenance_pending_is_visible_without_an_upgrade_retry_action(self):
        self.parent.update(status='succeeded',maintenance_pending=True,result={'head_fingerprint':'e'*64,
            'container_id':'8'*64,'release_digest':self.parent['target_release'],'pg_epoch':2,'root_epoch':4})
        self.assertContains(self.client.get(self.base),'原容量维护尚未结束')
        page=self.client.get(self.detail);self.assertContains(page,'应用已更新，维护待完成')
        self.assertContains(page,'不要再次升级');self.assertNotContains(page,'name="confirmed"')

    def test_catalog_feature_metadata_is_strictly_validated(self):
        client=ControlClient(target('local'))
        self.assertEqual(client.catalog()['application_upgrade_review_control']['protocol'],1)
        for change in ({'protocol':True},{'asynchronous':1},{'configured':'yes'}):
            self.catalog['application_upgrade_review_control']={'protocol':1,'asynchronous':True,'configured':True,**change}
            with self.subTest(change=change),self.assertRaises(InstallationUnavailable):client.catalog()
        self.catalog['application_upgrade_review_control']={'protocol':1,'asynchronous':True,'configured':True}
        for change in ({'protocol':True},{'asynchronous':1},{'configured':'yes'}):
            self.catalog['application_upgrade_recovery_control']={'protocol':1,'asynchronous':True,'configured':True,**change}
            with self.subTest(recovery=change),self.assertRaises(InstallationUnavailable):client.catalog()

    def test_compensation_metadata_is_preserved_and_rejects_invalid_flags(self):
        client=ControlClient(target('local'))
        for key in ('application_compensation_control','application_compensation_cleanup_control'):
            self.catalog[key]={'protocol':1,'asynchronous':True,'configured':True,'execution_ready':True}
            self.assertEqual(client.catalog()[key]['execution_ready'],True)
            for change in ({'protocol':True},{'configured':'yes'},{'execution_ready':1}):
                self.catalog[key]={'protocol':1,'asynchronous':True,'configured':True,'execution_ready':True,**change}
                with self.assertRaises(InstallationUnavailable):client.catalog()
            self.catalog[key]={'protocol':1,'asynchronous':True,'configured':True,'execution_ready':True}

    def test_approved_restore_reference_can_manage_its_original_upgrade(self):
        from pluginhost.service_install.upgrade_client import UpgradeClient
        installation=self.catalog['completed_installation']['id']
        self.catalog['completed_installation']=None
        self.catalog['restore_control']={'protocol':1,'asynchronous':True,'configured':True,
            'execution_ready':True,'actions':['create'],'reference':{
                'kind':'published_upgrade_backup_v1','installation_id':installation,
                'business_instance_id':'source-business','source_deployment_id':'source-slot'}}
        self.assertEqual(self.client.get(self.base).status_code,200)
        with self.assertRaises(InstallationUnavailable):UpgradeClient(target('local')).peer(self.deployment,str(uuid.uuid4()))

    def test_restore_navigation_only_links_an_explicit_supported_deployment(self):
        from pluginhost.service_install.upgrades import entry_url
        self.assertEqual(entry_url(target('local'),self.deployment),self.base)
        self.assertEqual(entry_url(target('local'),''),'')
        self.catalog.pop('application_upgrade_review_control')
        self.assertEqual(entry_url(target('local'),self.deployment),'')

    def recovery_intent(self,action):
        from django.core import signing
        page=self.client.get(self.detail);self.assertEqual(page.status_code,200)
        for value in re.findall(r'name="intent" value="([^"]+)"',page.content.decode()):
            value=html.unescape(value)
            if signing.loads(value,salt='host-upgrade-review-intent-v1').get('action')==action:return value
        self.fail('Missing original recovery action '+action)

    def inspected_recovery(self):
        self.catalog['application_upgrade_recovery_control']={'protocol':1,'asynchronous':True,'configured':True}
        read=self.recovery_intent('inspect-original')
        self.assertEqual(self.post({'intent':read,'confirmed':'yes'}).status_code,302)
        self.recovery.update(status='succeeded',epoch=1,result={'stage':'before_stop','resources_verified':True,
            'original_id':self.identity,'deployment_id':self.deployment,'head_fingerprint':'b'*64})

    def test_original_recovery_has_separate_signed_write_action_and_pending_readback(self):
        self.inspected_recovery();intent=self.recovery_intent('continue-original')
        self.assertEqual(self.post({'intent':intent,'confirmed':'yes'}).status_code,302)
        page=self.client.get(self.detail);self.assertContains(page,'继续原任务已排队');self.assertEqual(page.get('Refresh'),'5')
        self.assertNotContains(page,'name="confirmed"')
        result={'head_fingerprint':'e'*64,'container_id':'8'*64,'release_digest':'a'*64,'pg_epoch':3,'root_epoch':5}
        self.parent.update(status='succeeded',result=result)
        self.recovery.update(status='succeeded',epoch=1,result={'stage':'complete','resources_verified':True,
            'original_id':self.identity,'deployment_id':self.deployment,'head_fingerprint':'e'*64,'maintenance_epoch':5})
        self.assertContains(self.client.get(self.detail),'原任务已继续完成')

    def test_original_recovery_lost_response_reuses_action_but_new_login_cannot_reuse_intent(self):
        self.inspected_recovery();intent=self.recovery_intent('continue-original');self.drop=True
        first=self.post({'intent':intent,'confirmed':'yes'});self.assertEqual(first.status_code,503)
        self.assertContains(first,html.escape(intent,quote=True),status_code=503)
        self.assertEqual(self.post({'intent':intent,'confirmed':'yes'}).status_code,302)
        self.assertEqual(sum(m=='application_upgrade_recovery_submit' and v['action']=='continue-original' for m,v in self.calls),1)
        self.client.logout();self.client.force_login(self.actor)
        self.client.cookies[settings.CSRF_COOKIE_NAME]='C'*32
        self.assertEqual(self.post({'intent':intent,'confirmed':'yes'}).status_code,400)
