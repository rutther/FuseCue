from io import StringIO
import json
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.core.management import call_command, CommandError, get_commands
from django.test import TestCase, override_settings
from identity.models import Workspace, Membership, ServiceInstallation


class InitializationTests(TestCase):
    @override_settings(CONVERSATIONS_HEALTH_TOKEN='unit-health-token-not-for-deployment',
                       CONVERSATIONS_INSTANCE_ID='isolated-instance',CONVERSATIONS_RELEASE_DIGEST='a'*64)
    def test_readiness_requires_admission_installed_but_does_not_confuse_closed_writes_with_dead_app(self):
        self.initialize(self.payload())
        headers={'HTTP_AUTHORIZATION':'Bearer unit-health-token-not-for-deployment'}
        with patch('service.readiness.admission_state',return_value=None,create=True):
            self.assertEqual(self.client.get('/health/ready',**headers).status_code,503)
        with patch('service.readiness.admission_state',return_value=False,create=True):
            self.assertEqual(self.client.get('/health/ready',**headers).status_code,200)

    def payload(self, **kwargs):
        return {'operation_id': 'a0000000-0000-4000-8000-000000000001',
                'instance_id': 'isolated-instance', 'release_digest': 'a' * 64,
                'username': 'initial-admin', 'password': 'unittest-Strong!927-Only',
                'workspace_name': 'Independent support', 'workspace_slug': 'support', **kwargs}

    def initialize(self, payload):
        output = StringIO()
        with patch('sys.stdin', StringIO(json.dumps(payload))):
            call_command('initialize_service', stdout=output, stderr=StringIO())
        return output.getvalue()

    def test_real_initialization_commits_admin_workspace_and_receipt(self):
        payload = self.payload()
        output = self.initialize(payload)
        user = get_user_model().objects.get(username='initial-admin')
        self.assertTrue(user.check_password(payload['password']))
        self.assertTrue(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertEqual(Membership.objects.get(user=user).role, 'admin')
        self.assertEqual(Workspace.objects.count(), 1)
        self.assertEqual(ServiceInstallation.objects.get(pk=1).instance_id, 'isolated-instance')
        self.assertNotIn(payload['password'], output)

    def test_retry_is_idempotent_and_does_not_reset_existing_password(self):
        self.initialize(self.payload())
        user = get_user_model().objects.get(username='initial-admin')
        user.set_password('Changed-after-install!927')
        user.save()
        self.initialize(self.payload())
        user.refresh_from_db()
        self.assertTrue(user.check_password('Changed-after-install!927'))
        self.assertEqual(Workspace.objects.count(), 1)

    def test_mismatched_or_unowned_existing_database_is_not_overwritten(self):
        Workspace.objects.create(name='Existing', slug='existing')
        with self.assertRaises(CommandError):
            self.initialize(self.payload())
        self.assertFalse(get_user_model().objects.exists())
        self.assertFalse(ServiceInstallation.objects.exists())

    def test_provision_preflight_refuses_existing_schema_before_migration(self):
        self.assertIn('check_install_target', get_commands())
        Workspace.objects.create(name='Must retain', slug='retain')
        with self.assertRaises(CommandError):
            call_command('check_install_target', stdout=StringIO(), stderr=StringIO())
        self.assertEqual(Workspace.objects.get().name, 'Must retain')

    def test_same_operation_cannot_silently_change_install_identity(self):
        self.initialize(self.payload())
        with self.assertRaises(CommandError):
            self.initialize(self.payload(instance_id='another-instance'))
        self.assertEqual(ServiceInstallation.objects.get(pk=1).instance_id, 'isolated-instance')

    def test_weak_password_and_secret_errors_never_leave_partial_install(self):
        with self.assertRaises(CommandError) as caught:
            self.initialize(self.payload(password='123'))
        self.assertFalse(ServiceInstallation.objects.exists())
        self.assertFalse(Workspace.objects.exists())
        self.assertNotIn('123', str(caught.exception))

    @override_settings(CONVERSATIONS_HEALTH_TOKEN='unit-health-token-not-for-deployment',
                       CONVERSATIONS_INSTANCE_ID='isolated-instance', CONVERSATIONS_RELEASE_DIGEST='a' * 64)
    def test_readiness_is_guarded_and_requires_initialized_database(self):
        self.assertEqual(self.client.get('/health/ready').status_code, 403)
        headers = {'HTTP_AUTHORIZATION': 'Bearer unit-health-token-not-for-deployment'}
        self.assertEqual(self.client.get('/health/ready', **headers).status_code, 503)
        self.initialize(self.payload())
        response = self.client.get('/health/ready', **headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['instance_id'], 'isolated-instance')
        self.assertEqual(response.json()['release_digest'], 'a' * 64)
