from datetime import timedelta
from pathlib import Path
import tempfile

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from pluginhost.models import PluginArtifact, PluginExecutorHeartbeat, PluginInstallation, PluginOperation
from pluginhost.operations import claim_operation, submit_operation
from pluginhost.tests import test_bootstrap
from pluginhost.tests.database import SiteSchemaMixin


class PluginManagerViewTests(SiteSchemaMixin, TestCase):
    def setUp(self):
        self.fixture = test_bootstrap.BootstrapTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.admin = get_user_model().objects.create_superuser('plugin-manager', password='isolated-only')
        self.client.force_login(self.admin)
        self.upload_root = self.fixture.root / 'web-staging'
        override = override_settings(SITEOS_PLUGIN_UPLOAD_ROOT=self.upload_root,
                                     SITEOS_PLUGIN_TRUST_ROOTS_FILE=str(self.fixture.trust_file))
        override.enable()
        self.addCleanup(override.disable)

    def upload(self, data=None):
        return self.client.post(reverse('console:system_plugin_upload'), {
            'package': SimpleUploadedFile('independent.ncpkg', data or self.fixture.fixture.data),
        })

    def test_manager_uses_existing_shell_has_one_navigation_and_get_is_read_only(self):
        response = self.client.get(reverse('console:system_plugins'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '安装插件包')
        self.assertContains(response, 'id="nc-primary-sidebar"', count=1)
        self.assertContains(response, '安装执行器未连接')
        self.assertFalse(PluginOperation.objects.exists())
        self.assertFalse(PluginArtifact.objects.exists())

    def test_verified_upload_is_staged_but_does_not_install_or_execute(self):
        response = self.upload()
        self.assertEqual(response.status_code, 302)
        artifact = PluginArtifact.objects.get()
        self.assertTrue((self.upload_root / artifact.storage_key).is_file())
        self.assertFalse(PluginInstallation.objects.exists())
        self.assertFalse(PluginOperation.objects.exists())
        detail = self.client.get(response.url)
        self.assertContains(detail, '签名已核验')
        self.assertContains(detail, '安装执行器未连接')

    def test_unknown_signature_and_duplicate_version_are_rejected_without_execution(self):
        response = self.upload(b'not signed')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(PluginArtifact.objects.exists())
        self.upload()
        bundle_fixture = self.fixture.fixture.fixture
        data = bundle_fixture.bundle(manifest={**bundle_fixture.manifest, 'name': 'different bytes'})
        response = self.upload(data)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(PluginArtifact.objects.count(), 1)
        self.assertFalse(PluginOperation.objects.exists())

    def test_non_admin_and_post_without_csrf_cannot_stage_packages(self):
        staff = get_user_model().objects.create_user('non-admin', password='isolated-only', is_staff=True)
        staff.groups.add(Group.objects.create(name='SiteOS Sales'))
        self.client.force_login(staff)
        self.assertEqual(self.upload().status_code, 403)
        self.assertFalse(self.upload_root.exists())
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.admin)
        self.assertEqual(csrf_client.post(reverse('console:system_plugin_upload')).status_code, 403)

    def test_offline_or_stale_executor_cannot_accept_install_request(self):
        self.upload()
        artifact = PluginArtifact.objects.get()
        payload = {'action': 'install', 'plugin_id': artifact.plugin_id, 'artifact': str(artifact.pk),
                   'expected_revision': 0, 'idempotency_key': 'install-once', 'confirm': 'on'}
        endpoint = reverse('console:system_plugin_operation_create')
        self.assertEqual(self.client.post(endpoint, payload).status_code, 503)
        PluginExecutorHeartbeat.objects.create(key='deployment', worker_id='synthetic-test-only', last_seen=timezone.now() - timedelta(minutes=10))
        self.assertEqual(self.client.post(endpoint, payload).status_code, 503)
        PluginExecutorHeartbeat.objects.update(last_seen=timezone.now())
        response = self.client.post(endpoint, payload)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(PluginOperation.objects.get().status, 'queued')
        self.assertFalse(PluginInstallation.objects.exists())

    def test_system_admin_role_can_manage_without_mutating_existing_django_grants(self):
        operator = get_user_model().objects.create_user('role-operator', password='isolated-only', is_staff=True)
        operator.groups.add(Group.objects.create(name='SiteOS System Admin'))
        self.client.force_login(operator)
        self.assertEqual(self.upload().status_code, 302)
        self.assertFalse(operator.user_permissions.exists())

    def test_operation_status_is_readable_without_exposing_executor_authority(self):
        self.upload()
        artifact = PluginArtifact.objects.get()
        operation = submit_operation(actor=self.admin, action='install', plugin_id=artifact.plugin_id,
                                     artifact=artifact, expected_revision=0, idempotency_key='status-contract')
        lease = claim_operation(operation.pk, worker_id='private-worker-reference')
        url = reverse('console:system_plugin_operation', args=[operation.pk])
        page = self.client.get(url)
        self.assertContains(page, '任务已提交')
        self.assertContains(page, '执行器已接单')
        self.assertNotContains(page, str(lease.token))
        status = self.client.get(url + '?format=json')
        self.assertEqual(status.json()['status'], 'running')
        self.assertNotIn('lease_token', status.json())
        self.assertNotContains(status, 'private-worker-reference')
