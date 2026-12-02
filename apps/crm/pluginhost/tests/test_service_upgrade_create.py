"""First upgrade uses the existing bounded queue, CSRF and stable intent."""
import copy
import html
import re
import uuid
from unittest.mock import patch
from django.conf import settings
from django.test import TransactionTestCase,override_settings
from pluginhost.service_install.client import InstallationUnavailable
from pluginhost.tests import test_service_upgrade_pages as existing


@override_settings(SITEOS_SERVICE_INSTALL_AGENTS=existing.AGENTS,SITEOS_PLUGIN_DEPLOYMENT_OPERATOR_GROUPS=())
class ServiceUpgradeCreateTests(TransactionTestCase):
    _fixture_teardown=existing.ServiceUpgradePageTests._fixture_teardown

    def setUp(self):
        existing.ServiceUpgradePageTests.setUp(self)
        self.new_request=None
        self.new_key=None
        self.allow_new=True
        self.head='b'*64

    def call(self,method,values):
        if method=='application_upgrade_catalog':
            return {'deployment_id':self.deployment,'supported':self.allow_new,
                'current_release':'b'*64,'expected_head':self.head,'current_version':'0.1.38',
                'versions':[{'release_digest':'a'*64,'version':'0.1.41'}]}
        if method=='application_upgrade_key' and values['request_key'].startswith('host-upgrade-create-'):
            return copy.deepcopy(self.new_request) if values['request_key']==self.new_key else None
        if method=='application_upgrade_submit':
            self.calls.append((method,dict(values)))
            self.assertEqual(values['confirmation'],'UPGRADE APPLICATION ONLY')
            self.new_key=values['request_key']
            self.new_request={**self.parent,'id':str(uuid.uuid4()),'status':'queued','epoch':0,'root_epoch':None}
            if self.drop:self.drop=False;raise InstallationUnavailable('lost-response')
            return copy.deepcopy(self.new_request)
        return existing.ServiceUpgradePageTests.call(self,method,values)

    def create_intent(self):
        page=self.client.get(self.base)
        self.assertEqual(page.status_code,200)
        match=re.search(r'name="intent" value="([^"]+)"',page.content.decode())
        self.assertIsNotNone(match)
        return html.unescape(match.group(1))

    def create_post(self,token,**extra):
        return self.client.post(self.base+'create/',{'intent':token,'confirmed':'yes',**extra},
            HTTP_X_CSRFTOKEN=self.client.cookies[settings.CSRF_COOKIE_NAME].value)

    def test_create_lost_reply_replays_original_key(self):
        token=self.create_intent();self.drop=True
        self.assertEqual(self.create_post(token).status_code,503)
        response=self.create_post(token)
        self.assertEqual(response.status_code,302)
        self.assertEqual(response.url,self.base+self.new_request['id']+'/')
        self.assertEqual(sum(m=='application_upgrade_submit' for m,v in self.calls),1)

    def test_create_rejects_changed_head_and_extra_target(self):
        token=self.create_intent();self.head='c'*64
        self.assertEqual(self.create_post(token).status_code,400)
        self.head='b'*64
        self.assertEqual(self.create_post(token,target_release='c'*64).status_code,400)
        self.assertIsNone(self.new_request)

    def test_create_requires_confirmation_csrf_and_current_session(self):
        token=self.create_intent()
        self.assertEqual(self.client.post(self.base+'create/',{'intent':token,'confirmed':'yes'}).status_code,403)
        self.assertEqual(self.create_post(token,confirmed='no').status_code,400)
        self.client.logout();self.client.force_login(self.actor)
        self.client.cookies[settings.CSRF_COOKIE_NAME]='C'*32
        self.assertEqual(self.create_post(token).status_code,400)
        self.assertIsNone(self.new_request)

    def test_disabled_catalog_has_no_new_upgrade_form(self):
        self.allow_new=False
        self.assertNotContains(self.client.get(self.base),'name="confirmed"')
