import time
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied
from django.db import OperationalError
from django.middleware.csrf import CsrfViewMiddleware
from django.test import RequestFactory, SimpleTestCase
from django.urls import reverse

from . import host_monitor_store as store, host_monitor_views as views
from .access import allowed_roles_for_view, SYSTEM_ROLES


class HostMonitorTests(SimpleTestCase):
    def setUp(self):
        directory=TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root=Path(directory.name)
        (self.root/'settings').mkdir()
        store.initialize(self.root)

    def request(self,user):
        req=RequestFactory().get('/admin/system/monitor/resources/?minutes=5')
        req.user=user
        return req

    def test_windows_and_permission(self):
        self.assertEqual(reverse('console:system_monitor'),'/admin/system/monitor/')
        for name in ('system_monitor','system_monitor_resources','system_monitor_configuration'):
            self.assertEqual(allowed_roles_for_view(name),SYSTEM_ROLES)
        self.assertEqual(views.resources(self.request(AnonymousUser())).status_code,302)
        sales=SimpleNamespace(is_authenticated=True,is_active=True,_console_request_role_keys=frozenset({'sales'}))
        with self.assertRaises(PermissionDenied):
            views.resources(self.request(sales))
        admin=SimpleNamespace(is_authenticated=True,is_active=True,is_superuser=True)
        with self.settings(HOST_MONITOR_ROOT=self.root):
            req=self.request(admin)
            self.assertEqual(views.resources(req).status_code,200)
            req.GET={'minutes':'999'}
            self.assertEqual(views.resources(req).status_code,400)

    def test_sampling_version_and_retention(self):
        t=int(time.time())
        def sample(ts, interval, rev):
            return dict(ts=ts,interval=interval,sampling_revision=rev,
                        **dict.fromkeys(store.FIELDS,1),volumes=[])
        self.assertEqual(store.series(self.root,5)['status'],'waiting')
        with closing(store.connection(self.root/'samples.db','rw')) as db:
            store.record(db,sample(t-9000,5,1),6)
            store.record(db,sample(t-20,5,1),6)
        new=store.configure(self.root,1,15,1,27)
        self.assertEqual(store.series(self.root,5,t)['status'],'stale')
        with self.assertRaises(store.Conflict):
            store.configure(self.root,1,5,24,27)
        self.assertEqual(len(store.audit(self.root)),1)
        with closing(store.connection(self.root/'samples.db','rw')) as db:
            store.record(db,sample(t,15,new['sampling_revision']),1)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM samples').fetchone()[0],2)
        data=store.series(self.root,5,t)
        self.assertTrue(data['applied'])
        self.assertEqual(data['status'],'live')
        self.assertEqual(data['policy']['hours'],1)

    def test_dashboard_template_and_settings_submission(self):
        actor=SimpleNamespace(is_authenticated=True,is_active=True,is_superuser=True,pk=24,
                              get_username=lambda:'monitor-test')
        req=self.request(actor)
        with self.settings(HOST_MONITOR_ROOT=self.root), patch.object(views,'build_navigation',return_value=[]), \
                patch('console.branding.Site.objects.filter', side_effect=OperationalError('business database offline')):
            page=views.dashboard(req)
            self.assertContains(page,'网络接口')
            self.assertContains(page,'/admin/system/monitor/resources/')
            self.assertNotContains(page,'模拟备份')
            req=RequestFactory().post(reverse('console:system_monitor_configuration'),
                                      {'revision':1,'interval':30,'hours':6},content_type='application/json')
            req.user=actor
            csrf=CsrfViewMiddleware(lambda request: None)
            self.assertEqual(csrf.process_view(req,views.configuration,(),{}).status_code,403)
            self.assertEqual(views.configuration(req).status_code,200)
            self.assertEqual(views.configuration(req).status_code,409)
            self.assertEqual(store.audit(self.root)[0]['actor'],24)
