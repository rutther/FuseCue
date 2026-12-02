"""Host persistence/authority contracts. Provider protocol has separate tests."""
import base64
from datetime import timedelta
import hashlib
import uuid
from types import SimpleNamespace
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.test import TransactionTestCase, override_settings
from django.db import transaction
from django.db import connection as database_connection
from django.conf import settings
from django.utils import timezone
from pluginhost.models import PluginInstallation, PluginSiteState, PluginAccessGrant
from pluginhost.operations import register_artifact
from pluginhost.sdk_access import require_access
from pluginhost.tests.database import SiteSchemaMixin
from pluginhost.tests import test_artifacts
from sitecore.models import Site

KEYS = {'test': base64.b64encode(b'k' * 32).decode()}
SCOPES = ['openid', 'workspaces.read', 'conversations.read', 'conversations.reply']


class FakeProvider:
    """Only local state fences use this stub; it is not protocol/HTTP evidence."""
    subject = 'synthetic-person-subject'
    instance_key = uuid.UUID('60d4a8a1-a427-42ba-b25a-54cde5eff186')
    workspace_key = uuid.UUID('0deae91a-50c5-4192-85c7-23b70b2bb715')
    def authorize(self, **kwargs):
        return 'https://service.example.invalid/oauth/authorize/?state=' + kwargs['state']

    def exchange(self, **kwargs):
        return {'subject': self.subject, 'tokens': {'access_token': 'a' * 40, 'refresh_token': 'r' * 40,
                'token_type': 'Bearer', 'scope': ' '.join(SCOPES), 'expires_at': int(timezone.now().timestamp()) + 300}}

    def instance(self, tokens):
        return {'instance_key': str(self.instance_key), 'api_version': '1', 'instance_id': 'synthetic-service'}

    def workspaces(self, tokens):
        return {'results': [{'id': 7, 'key': str(self.workspace_key), 'name': 'Remote support'}]}

    def refresh(self, tokens):
        return {'tokens': {**tokens, 'access_token': 'b' * 40, 'refresh_token': 's' * 40,
                          'expires_at': int(timezone.now().timestamp()) + 300}, 'id_token': None}

    def revoke(self, tokens):
        return None


class ServiceConnectionFixture:
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if Site._meta.db_table not in database_connection.introspection.table_names():
            with database_connection.schema_editor() as editor:
                editor.create_model(Site)

    def _fixture_teardown(self):
        # Do not disable the immutable artifact/audit triggers just to flush.
        # Keep owned test rows until the disposable database is destroyed.
        self.assertTrue(settings.SITEOS_SERVICE_CONNECTOR_TEST)
        if database_connection.vendor == 'sqlite':
            self.assertTrue(database_connection.settings_dict['NAME'].startswith('file:memorydb_default'))
        else:
            self.assertEqual(database_connection.vendor, 'postgresql')
            self.assertTrue(database_connection.settings_dict['NAME'].startswith('service_connector_test_'))

    def setUp(self):
        self.uid = uuid.uuid4().hex[:12]
        fixture = test_artifacts.SignedBundleTests()
        fixture.setUp()
        fixture.manifest['id'] = getattr(self, 'plugin_test_id', None) or 'acme.connector-' + self.uid
        fixture.manifest['version'] = '1.0.0.dev' + str(int(self.uid, 16))
        fixture.manifest['permissions'] = ['connections.manage', 'connections.use', 'conversations.read',
                                           'conversations.reply', 'conversations.assign', 'panels.read']
        self.bundle = fixture.verify(fixture.bundle())
        self.enterContext(override_settings(SITEOS_PLUGIN_SNAPSHOT=SimpleNamespace(bundles=(self.bundle,))))
        self.installation, _ = PluginInstallation.objects.get_or_create(plugin_id=self.bundle.plugin_id)
        self.installation.artifact = register_artifact(self.bundle)
        self.installation.save()
        self.site = Site.objects.create(code='connector_' + self.uid, name='Host site', base_url='https://website.example.invalid')
        PluginSiteState.objects.create(site=self.site, installation=self.installation, enabled=True)
        self.user = get_user_model().objects.create_user('connector-' + self.uid, is_staff=True)
        self.grant = PluginAccessGrant.objects.create(site=self.site, installation=self.installation,
            user=self.user, permissions=fixture.manifest['permissions'])
        self.context = require_access(self.user, self.bundle.plugin_id, self.site.pk, 'connections.manage')
        self.fake = FakeProvider()
        self.patch_provider = self.enterContext(patch('pluginhost.service_connections.flows.provider_for', return_value=self.fake))

    def create(self, **changes):
        from pluginhost.service_connections.flows import create_connection
        values = dict(key=uuid.uuid4(), label='Synthetic remote service',
            origin='https://service.example.invalid', callback_uri='https://website.example.invalid/callback/',
            client_id='synthetic-client', client_secret='synthetic-service-secret', scopes=SCOPES,
            workspace_id=7, workspace_key=self.fake.workspace_key)
        return create_connection(self.context, **{**values, **changes})

    def begin(self, connection, session='synthetic-host-session'):
        from pluginhost.service_connections.flows import begin_authorization
        return begin_authorization(self.context, connection_id=connection.pk, session_key=session)

    def complete(self, start, session='synthetic-host-session'):
        from pluginhost.service_connections.flows import finish_authorization
        return finish_authorization(self.context, state=start['state'], session_key=session,
            response_url='https://website.example.invalid/callback/?code=synthetic-code&state=' + start['state'])


@override_settings(SITEOS_SERVICE_CONNECTOR_KEYS=KEYS, SITEOS_SERVICE_CONNECTOR_ACTIVE_KEY='test')
class ServiceConnectionTests(ServiceConnectionFixture, TransactionTestCase):

    def test_attempt_and_tokens_are_encrypted_state_only_has_digest_and_refresh_replay_is_impossible(self):
        from pluginhost.models import ServiceAuthorizationAttempt, ServiceDelegation
        from pluginhost.service_connections.flows import ConnectionConflict, access_token
        connection = self.create()
        self.assertNotIn(b'synthetic-service-secret', bytes(connection.client_secret_cipher))
        start = self.begin(connection)
        attempt = ServiceAuthorizationAttempt.objects.get(connection=connection)
        self.assertEqual(attempt.state_digest, hashlib.sha256(start['state'].encode()).hexdigest())
        self.assertNotIn(start['state'].encode(), bytes(attempt.payload_cipher))
        delegation = self.complete(start)
        self.assertEqual(delegation.subject, self.fake.subject)
        self.assertNotIn(b'a' * 40, bytes(delegation.tokens_cipher))
        with self.assertRaises(ConnectionConflict):
            self.complete(start)
        self.assertEqual(ServiceDelegation.objects.filter(connection=connection).count(), 1)
        self.assertEqual(access_token(self.context, connection_id=connection.pk, scope='conversations.read'), 'a' * 40)

    def test_wrong_browser_expiry_and_connection_revocation_cannot_complete(self):
        from pluginhost.models import ServiceAuthorizationAttempt
        from pluginhost.service_connections.flows import ConnectionConflict
        connection = self.create()
        start = self.begin(connection)
        with self.assertRaises(ConnectionConflict):
            self.complete(start, session='another-session')
        self.assertIsNone(ServiceAuthorizationAttempt.objects.get(connection=connection).consumed_at)
        ServiceAuthorizationAttempt.objects.filter(connection=connection).update(expires_at=timezone.now() - timedelta(seconds=1))
        with self.assertRaises(ConnectionConflict):
            self.complete(start)
        start = self.begin(connection)
        type(connection).objects.filter(pk=connection.pk).update(enabled=False)
        with self.assertRaises(PermissionDenied):
            self.complete(start)

    def test_person_and_instance_mapping_cannot_silently_change_and_new_credentials_are_queued_for_revoke(self):
        from pluginhost.models import ServiceRevocation
        from pluginhost.service_connections.flows import ConnectionConflict
        connection = self.create()
        self.complete(self.begin(connection))
        self.fake.subject = 'another-person-with-same-email'
        with self.assertRaises(ConnectionConflict):
            self.complete(self.begin(connection))
        self.assertEqual(ServiceRevocation.objects.filter(connection=connection).count(), 1)
        self.fake.subject = 'synthetic-person-subject'
        self.fake.instance_key = uuid.uuid4()
        with self.assertRaises(ConnectionConflict):
            self.complete(self.begin(connection))

    def test_current_host_permissions_and_workspace_plugin_state_are_rechecked(self):
        from pluginhost.service_connections.flows import access_token
        connection = self.create()
        self.complete(self.begin(connection))
        self.grant.permissions = ['connections.use', 'conversations.read']
        self.grant.save()
        with self.assertRaises(PermissionDenied):
            access_token(self.context, connection_id=connection.pk, scope='conversations.reply')
        self.assertEqual(access_token(self.context, connection_id=connection.pk, scope='conversations.read'), 'a' * 40)
        PluginSiteState.objects.filter(site=self.site).update(enabled=False)
        with self.assertRaises(PermissionDenied):
            access_token(self.context, connection_id=connection.pk, scope='conversations.read')


    def test_refresh_claim_commits_before_network_and_a_second_caller_cannot_replay(self):
        from pluginhost.models import ServiceDelegation
        from pluginhost.service_connections.flows import access_token, ConnectionBusy
        connection = self.create()
        delegation = self.complete(self.begin(connection))
        ServiceDelegation.objects.filter(pk=delegation.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        original = self.fake.refresh
        def refresh(tokens):
            row = ServiceDelegation.objects.get(pk=delegation.pk)
            self.assertEqual(row.state, 'refreshing')
            self.assertIsNotNone(row.refresh_lease)
            if database_connection.vendor == 'postgresql':
                observer = database_connection.copy(alias='refresh-commit-observer')
                observer.settings_dict['OPTIONS'].pop('pool', None)
                try:
                    with observer.cursor() as cursor:
                        cursor.execute('SELECT state,refresh_lease FROM pluginhost_servicedelegation WHERE id=%s', [row.pk])
                        self.assertEqual(cursor.fetchone(), ('refreshing', row.refresh_lease))
                finally:
                    observer.close()
            with self.assertRaises(ConnectionBusy):
                access_token(self.context, connection_id=connection.pk, scope='conversations.read')
            return original(tokens)
        with patch.object(self.fake, 'refresh', side_effect=refresh):
            self.assertEqual(access_token(self.context, connection_id=connection.pk, scope='conversations.read'), 'b' * 40)
        self.assertEqual(ServiceDelegation.objects.get(connection=connection).state, 'active')

    def test_lost_refresh_response_requires_new_authorization_not_replay(self):
        from pluginhost.models import ServiceDelegation
        from pluginhost.service_connections.flows import access_token, AuthorizationRequired
        from pluginhost.service_connections.provider import ProviderError
        connection = self.create()
        delegation = self.complete(self.begin(connection))
        ServiceDelegation.objects.filter(pk=delegation.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        with patch.object(self.fake, 'refresh', side_effect=ProviderError('synthetic-lost-response')) as remote:
            for _ in range(2):
                with self.assertRaises(AuthorizationRequired):
                    access_token(self.context, connection_id=connection.pk, scope='conversations.read')
            self.assertEqual(remote.call_count, 1)
        self.assertEqual(ServiceDelegation.objects.get(connection=connection).state, 'reauthorize')

    def test_disconnect_denies_local_use_before_remote_revocation_and_queue_is_persistent(self):
        from pluginhost.models import ServiceRevocation
        from pluginhost.service_connections.flows import disconnect_person, access_token, AuthorizationRequired, process_revocation
        connection = self.create()
        self.complete(self.begin(connection))
        disconnect_person(self.context, connection_id=connection.pk)
        with self.assertRaises(AuthorizationRequired):
            access_token(self.context, connection_id=connection.pk, scope='conversations.read')
        job = ServiceRevocation.objects.get(connection=connection)
        self.assertEqual(job.state, 'queued')
        self.assertNotIn(b'r' * 40, bytes(job.payload_cipher))
        process_revocation(job.pk)
        job.refresh_from_db()
        self.assertEqual(job.state, 'done')

    def test_old_refresh_lease_never_replays_potentially_rotated_token(self):
        from pluginhost.models import ServiceDelegation
        from pluginhost.service_connections.flows import access_token, AuthorizationRequired
        connection = self.create()
        delegation = self.complete(self.begin(connection))
        ServiceDelegation.objects.filter(pk=delegation.pk).update(state='refreshing', refresh_lease=uuid.uuid4(),
            refresh_started_at=timezone.now() - timedelta(minutes=2))
        with patch.object(self.fake, 'refresh') as remote, self.assertRaises(AuthorizationRequired):
            access_token(self.context, connection_id=connection.pk, scope='conversations.read')
        remote.assert_not_called()
        self.assertEqual(ServiceDelegation.objects.get(pk=delegation.pk).state, 'reauthorize')

    def test_refresh_scope_reduction_does_not_return_a_token_for_lost_capability(self):
        from pluginhost.models import ServiceDelegation
        from pluginhost.service_connections.flows import access_token, AuthorizationRequired
        connection = self.create()
        delegation = self.complete(self.begin(connection))
        ServiceDelegation.objects.filter(pk=delegation.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        result = self.fake.refresh({'scope': 'openid workspaces.read'})
        with patch.object(self.fake, 'refresh', return_value=result), self.assertRaises(AuthorizationRequired):
            access_token(self.context, connection_id=connection.pk, scope='conversations.read')

    def test_external_protocol_operations_refuse_an_enclosing_database_transaction(self):
        from pluginhost.service_connections.flows import ConnectionConflict
        connection = self.create()
        start = self.begin(connection)
        with transaction.atomic(), patch.object(self.fake, 'exchange', wraps=self.fake.exchange) as remote:
            with self.assertRaises(ConnectionConflict):
                self.complete(start)
        remote.assert_not_called()

    def test_explicit_workspace_mapping_requires_remote_uuid_and_reauthorizes_existing_people(self):
        from pluginhost.models import ServiceDelegation
        from pluginhost.service_connections.flows import bind_workspace, ConnectionConflict, AuthorizationRequired, access_token
        connection = self.create(workspace_id=None, workspace_key=None)
        delegation = self.complete(self.begin(connection))
        with self.assertRaises(ConnectionConflict):
            bind_workspace(self.context, connection_id=connection.pk, workspace_id=7,
                workspace_key=uuid.uuid4(), expected_revision=connection.revision)
        updated = bind_workspace(self.context, connection_id=connection.pk, workspace_id=7,
            workspace_key=self.fake.workspace_key, expected_revision=connection.revision)
        self.assertEqual(updated.remote_workspace_key, self.fake.workspace_key)
        self.assertEqual(ServiceDelegation.objects.get(pk=delegation.pk).state, 'reauthorize')
        with self.assertRaises(AuthorizationRequired):
            access_token(self.context, connection_id=connection.pk, scope='conversations.read')

    def test_website_connection_disable_is_versioned_and_enable_does_not_revive_tokens(self):
        from pluginhost.service_connections.flows import set_connection_enabled, ConnectionConflict, access_token, AuthorizationRequired
        connection = self.create()
        self.complete(self.begin(connection))
        disabled = set_connection_enabled(self.context, connection_id=connection.pk, enabled=False,
                                         expected_revision=connection.revision)
        with self.assertRaises(PermissionDenied):
            access_token(self.context, connection_id=connection.pk, scope='conversations.read')
        with self.assertRaises(ConnectionConflict):
            set_connection_enabled(self.context, connection_id=connection.pk, enabled=True,
                                   expected_revision=connection.revision)
        set_connection_enabled(self.context, connection_id=connection.pk, enabled=True, expected_revision=disabled.revision)
        with self.assertRaises(AuthorizationRequired):
            access_token(self.context, connection_id=connection.pk, scope='conversations.read')

    def test_revocation_drain_retries_failure_after_delay_not_in_a_hot_loop(self):
        from pluginhost.models import ServiceRevocation
        from pluginhost.service_connections.flows import disconnect_person
        from pluginhost.service_connections.worker import drain_revocations
        from pluginhost.service_connections.provider import ProviderError
        connection = self.create()
        self.complete(self.begin(connection))
        disconnect_person(self.context, connection_id=connection.pk)
        job = ServiceRevocation.objects.get(connection=connection)
        with patch.object(self.fake, 'revoke', side_effect=ProviderError('fixture-only-secret-must-not-log')) as remote:
            drain_revocations(limit=100)
            calls = remote.call_count
            self.assertGreater(calls, 0)
            drain_revocations(limit=100)
            self.assertEqual(remote.call_count, calls)
        job.refresh_from_db()
        self.assertEqual(job.state, 'queued')
        self.assertTrue(job.payload_cipher)
        ServiceRevocation.objects.filter(pk=job.pk).update(started_at=timezone.now()-timedelta(minutes=2))
        drain_revocations(limit=100)
        job.refresh_from_db()
        self.assertEqual(job.state, 'done')
        self.assertEqual(bytes(job.payload_cipher), b'')

    def test_revocation_drain_reclaims_expired_lease_but_not_active_worker(self):
        from pluginhost.models import ServiceRevocation
        from pluginhost.service_connections.flows import disconnect_person
        from pluginhost.service_connections.worker import drain_revocations
        connection = self.create()
        self.complete(self.begin(connection))
        disconnect_person(self.context, connection_id=connection.pk)
        job = ServiceRevocation.objects.get(connection=connection)
        ServiceRevocation.objects.filter(pk=job.pk).update(state='running', lease=uuid.uuid4(), started_at=timezone.now())
        drain_revocations(limit=100)
        job.refresh_from_db()
        self.assertEqual(job.state, 'running')
        ServiceRevocation.objects.filter(pk=job.pk).update(started_at=timezone.now()-timedelta(minutes=2))
        drain_revocations(limit=100)
        job.refresh_from_db()
        self.assertEqual(job.state, 'done')

    def test_revocation_command_executes_real_queue_and_keeps_output_secret_free(self):
        from io import StringIO
        from django.core.management import call_command
        from pluginhost.models import ServiceRevocation
        from pluginhost.service_connections.flows import disconnect_person
        connection = self.create()
        self.complete(self.begin(connection))
        disconnect_person(self.context, connection_id=connection.pk)
        output = StringIO()
        call_command('service_connection_worker', once=True, stdout=output)
        self.assertEqual(ServiceRevocation.objects.get(connection=connection).state, 'done')
        self.assertNotIn('aaaa', output.getvalue())
        self.assertIn('completed', output.getvalue())

    def test_revocation_worker_stops_before_claim_and_refuses_an_outer_transaction(self):
        from pluginhost.models import ServiceRevocation
        from pluginhost.service_connections.flows import disconnect_person, ConnectionConflict
        from pluginhost.service_connections.worker import drain_revocations
        connection = self.create()
        self.complete(self.begin(connection))
        disconnect_person(self.context, connection_id=connection.pk)
        job = ServiceRevocation.objects.get(connection=connection)
        drain_revocations(stopped=lambda: True)
        job.refresh_from_db()
        self.assertEqual(job.state, 'queued')
        with transaction.atomic(), self.assertRaises(ConnectionConflict):
            drain_revocations()
