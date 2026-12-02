"""Host actual auth/CSRF/ORM to the same published cleanup queue."""
import html,re
from django.test import TransactionTestCase,override_settings
from django.contrib.auth import get_user_model
from pluginhost.tests import test_compensation_pages as fixture


@override_settings(SITEOS_SERVICE_INSTALL_AGENTS=fixture.AGENTS,SITEOS_PLUGIN_DEPLOYMENT_OPERATOR_GROUPS=())
class HostPublishedCleanupPageTests(fixture._HostFixture,TransactionTestCase):
    normal_published=True

    def setUp(self):
        super().setUp()
        self.url=self.original_url;self.submit_url=self.url+'cleanup/'

    def token(self):
        page=self.client.get(self.url)
        self.assertContains(page,'完成发布收尾')
        return html.unescape(re.search(r'name="intent" value="([^"]+)"',page.content.decode()).group(1))

    def test_original_page_confirms_queues_and_reads_completed_cleanup(self):
        token=self.token()
        self.assertEqual(self.post(self.submit_url,{'intent':token,'confirmed':'yes'}).status_code,302)
        self.assertContains(self.client.get(self.url),'发布收尾已排队')
        self.assertEqual(self.agent.run_next()['status'],'succeeded')
        self.assertContains(self.client.get(self.url),'原发布收尾已有完成凭据')
        self.assertEqual(self.f.effects,1)

    def test_csrf_permission_unknown_field_and_lost_reply_keep_single_request(self):
        token=self.token()
        self.assertEqual(self.client.post(self.submit_url,{'intent':token,'confirmed':'yes'}).status_code,403)
        self.assertEqual(self.post(self.submit_url,{'intent':token,'confirmed':'yes','sql':'arbitrary'}).status_code,400)
        self.drop='application_upgrade_cleanup_submit'
        self.assertEqual(self.post(self.submit_url,{'intent':token,'confirmed':'yes'}).status_code,503)
        self.assertEqual(self.post(self.submit_url,{'intent':token,'confirmed':'yes'}).status_code,302)
        with self.q.store._write() as db:self.assertEqual(db.execute('SELECT count(*) FROM application_upgrade_cleanup').fetchone()[0],1)
        get_user_model().objects.filter(pk=self.actor.pk).update(is_superuser=False)
        self.assertEqual(self.client.get(self.url).status_code,403)
        self.assertEqual(self.post(self.submit_url,{'intent':token,'confirmed':'yes'}).status_code,403)
