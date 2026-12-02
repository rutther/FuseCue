"""Own local administration, never a machine-Bearer management back door."""
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password
from django.test import Client, TestCase, override_settings
from identity.models import Membership
from service_tests.test_workspace import WorkspaceFixture
from serviceauth.models import Application, WorkspaceGrant
from siteos_conversations.models import Event


@override_settings(CONVERSATIONS_PUBLIC_URL='https://service.example.invalid')
class ClientManagementTests(WorkspaceFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.url = self.root + 'api-clients/'

    def registration(self, kind='delegated', **changes):
        page = self.client.get(self.url + 'new/', {'kind': kind})
        self.assertEqual(page.status_code, 200)
        data = {'registration': page.context['form']['registration'].value(),
                'name': 'Synthetic website connection', 'kind': kind,
                'redirect_uris': 'https://website.example.invalid/callback/' if kind == 'delegated' else '',
                'scopes': ['workspaces.read', 'conversations.read'] if kind == 'delegated' else ['panels.read'],
                'inbox_ids': [str(self.inbox.pk)], **changes}
        return data

    def create(self, kind='delegated', **changes):
        payload = self.registration(kind, **changes)
        response = self.client.post(self.url + 'new/', payload)
        self.assertEqual(response.status_code, 200, response.content)
        app = Application.objects.get()
        return app, response, payload

    def test_registration_stores_hash_and_shows_secret_only_in_uncached_post(self):
        app, response, payload = self.create()
        secret = response.context['client_secret']
        self.assertGreaterEqual(len(secret), 48)
        self.assertNotEqual(app.client_secret, secret)
        self.assertTrue(check_password(secret, app.client_secret))
        self.assertEqual(app.algorithm, 'RS256')
        grant = app.workspace_grants.get(workspace=self.workspace)
        self.assertEqual(grant.inbox_ids, [self.inbox.pk])
        self.assertFalse(grant.all_inboxes)
        self.assertContains(response, '仅本次显示')
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(response['Referrer-Policy'], 'same-origin')
        url = self.url + str(app.key) + '/'
        self.assertNotContains(self.client.get(url), secret)
        self.assertNotContains(self.client.get(self.url), secret)
        self.assertNotIn(secret, str(Event.objects.values_list('payload', flat=True)))
        self.assertNotIn(secret, str(dict(self.client.session)))
        replay = self.client.post(self.url + 'new/', payload)
        self.assertEqual(replay.status_code, 409)
        self.assertEqual(Application.objects.count(), 1)
        self.assertNotContains(replay, secret, status_code=409)

    def test_management_requires_local_admin_membership_and_cookie_csrf(self):
        payload = self.registration()
        secured = Client(enforce_csrf_checks=True)
        secured.force_login(self.user)
        self.assertEqual(secured.post(self.url + 'new/', payload).status_code, 403)
        self.member.role = 'manager'
        self.member.save()
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url + 'new/', payload).status_code, 403)
        self.assertEqual(Application.objects.count(), 0)
        self.assertNotContains(self.client.get(self.root + 'inbox/'), 'API 客户端')

    def test_invalid_callback_or_cross_workspace_inbox_preserves_form_and_creates_nothing(self):
        for redirect in ('http://localhost/callback/', 'https://*.example.invalid/callback/',
                         'https://website.example.invalid/callback/#fragment', 'https://user:pass@example.invalid/callback/'):
            with self.subTest(redirect=redirect):
                result = self.client.post(self.url + 'new/', self.registration(redirect_uris=redirect))
                self.assertEqual(result.status_code, 400)
                self.assertContains(result, 'Synthetic website connection', status_code=400)
                self.assertEqual(Application.objects.count(), 0)
        result = self.client.post(self.url + 'new/', self.registration(inbox_ids=['999999']))
        self.assertEqual(result.status_code, 400)
        self.assertEqual(Application.objects.count(), 0)

    def test_registration_proof_is_bound_to_person_workspace_and_kind(self):
        payload = self.registration()
        payload['kind'] = 'machine'
        payload['redirect_uris'] = ''
        payload['scopes'] = ['panels.read']
        self.assertEqual(self.client.post(self.url + 'new/', payload).status_code, 400)
        payload = self.registration()
        another = get_user_model().objects.create_user('other-admin', is_staff=True)
        Membership.objects.create(workspace=self.workspace, user=another, role='admin')
        self.client.force_login(another)
        self.assertEqual(self.client.post(self.url + 'new/', payload).status_code, 400)
        self.assertEqual(Application.objects.count(), 0)

    def test_machine_registration_cannot_request_chat_write_permissions(self):
        bad = self.registration('machine', scopes=['conversations.reply'])
        self.assertEqual(self.client.post(self.url + 'new/', bad).status_code, 400)
        self.assertEqual(Application.objects.count(), 0)
        app, response, payload = self.create('machine')
        self.assertEqual(app.authorization_grant_type, 'client-credentials')
        self.assertEqual(app.redirect_uris, '')
        self.assertContains(response, '机器连接')

    def test_creation_requires_explicit_inbox_range_and_ui_escapes_client_names(self):
        payload = self.registration(inbox_ids=[])
        self.assertEqual(self.client.post(self.url + 'new/', payload).status_code, 400)
        self.assertEqual(Application.objects.count(), 0)
        app, response, _ = self.create(name='<script>do_not_execute()</script>')
        self.assertNotContains(response, '<script>do_not_execute()</script>')
        self.assertContains(response, '&lt;script&gt;do_not_execute()&lt;/script&gt;')

    def test_bearer_header_alone_cannot_log_into_local_management(self):
        anonymous = Client()
        response = anonymous.get(self.url, HTTP_AUTHORIZATION='Bearer synthetic-invalid-only')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response['Location'].startswith('/login/'))

    def test_openid_registration_cannot_claim_identity_readiness_without_signing_configuration(self):
        payload = self.registration(scopes=['openid', 'workspaces.read'])
        result = self.client.post(self.url + 'new/', payload)
        self.assertEqual(result.status_code, 400)
        self.assertContains(result, '身份签名', status_code=400)
        self.assertEqual(Application.objects.count(), 0)

    def test_grant_editor_refuses_enabling_unconfigured_openid_without_changing_scope(self):
        app, _, _ = self.create()
        grant = app.workspace_grants.get()
        result = self.client.post(self.url + str(app.key) + '/', {'action': 'grant', 'confirm': 'yes',
            'expected_revision': grant.revision, 'enabled': 'on', 'all_inboxes': 'on',
            'scopes': ['openid', 'workspaces.read']})
        self.assertEqual(result.status_code, 400)
        self.assertContains(result, '身份签名', status_code=400)
        grant.refresh_from_db()
        self.assertNotIn('openid', grant.scopes)

    def test_disable_reenable_rotate_are_versioned_and_explicitly_confirmed(self):
        app, response, _ = self.create()
        original = response.context['client_secret']
        url = self.url + str(app.key) + '/'
        payload = {'action': 'disable', 'expected_revision': app.authorization_revision}
        self.assertEqual(self.client.post(url, payload).status_code, 400)
        payload['confirm'] = 'yes'
        self.assertEqual(self.client.post(url, payload).status_code, 302)
        self.assertEqual(self.client.post(url, payload).status_code, 409)
        app.refresh_from_db()
        self.assertFalse(app.enabled)
        self.assertEqual(self.client.post(url, {'action': 'enable', 'confirm': 'yes',
            'expected_revision': app.authorization_revision}).status_code, 302)
        app.refresh_from_db()
        rotated = self.client.post(url, {'action': 'rotate', 'confirm': 'yes',
            'expected_revision': app.authorization_revision})
        self.assertEqual(rotated.status_code, 200)
        secret = rotated.context['client_secret']
        self.assertNotEqual(secret, original)
        app.refresh_from_db()
        self.assertFalse(check_password(original, app.client_secret))
        self.assertTrue(check_password(secret, app.client_secret))
        self.assertNotContains(self.client.get(url), secret)

    def test_grant_edit_rechecks_scope_and_version_without_changing_client_secret(self):
        app, response, _ = self.create()
        secret = response.context['client_secret']
        url = self.url + str(app.key) + '/'
        grant = app.workspace_grants.get()
        payload = {'action': 'grant', 'confirm': 'yes', 'expected_revision': grant.revision,
                   'scopes': ['workspaces.read'], 'all_inboxes': 'on', 'enabled': 'on'}
        self.assertEqual(self.client.post(url, payload).status_code, 302)
        self.assertEqual(self.client.post(url, payload).status_code, 409)
        grant.refresh_from_db()
        app.refresh_from_db()
        self.assertTrue(grant.all_inboxes)
        self.assertTrue(check_password(secret, app.client_secret))
        self.assertGreater(app.authorization_revision, 2)

    def test_list_and_detail_do_not_expose_other_workspace_clients(self):
        app, _, _ = self.create()
        foreign = Application.objects.create(user=self.user, kind='machine', name='Private other workspace',
            client_type='confidential', authorization_grant_type='client-credentials')
        WorkspaceGrant.objects.create(application=foreign, workspace=self.other, scopes=['panels.read'])
        self.assertNotContains(self.client.get(self.url), foreign.name)
        self.assertEqual(self.client.get(self.url + str(foreign.key) + '/').status_code, 404)
        self.assertEqual(self.client.post(self.url + str(foreign.key) + '/', {'action': 'disable'}).status_code, 404)
        foreign.refresh_from_db()
        self.assertTrue(foreign.enabled)

    def test_nonowner_workspace_admin_can_restrict_grant_but_not_rotate_shared_client(self):
        app, _, _ = self.create()
        other = get_user_model().objects.create_user('co-admin', is_staff=True)
        Membership.objects.create(workspace=self.workspace, user=other, role='admin')
        self.client.force_login(other)
        url = self.url + str(app.key) + '/'
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.post(url, {'action': 'rotate', 'confirm': 'yes',
            'expected_revision': app.authorization_revision}).status_code, 403)
        grant = app.workspace_grants.get()
        self.assertEqual(self.client.post(url, {'action': 'grant', 'confirm': 'yes',
            'expected_revision': grant.revision, 'scopes': ['workspaces.read'],
            'inbox_ids': [str(self.inbox.pk)]}).status_code, 302)

    @override_settings(CONVERSATIONS_PUBLIC_URL='')
    def test_unconfigured_origin_cannot_register_a_seemingly_ready_connection(self):
        result = self.client.get(self.url + 'new/')
        self.assertEqual(result.status_code, 503)
        self.assertContains(result, '服务访问地址', status_code=503)
        self.assertEqual(Application.objects.count(), 0)
