"""Standard OAuth endpoints, then the existing scoped domain/API commands."""
import base64
import hashlib
import json
from urllib.parse import parse_qs, urlencode, urlsplit

from django.conf import settings
from django.test import Client, TestCase, SimpleTestCase, override_settings
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from oauth2_provider.models import get_access_token_model, get_refresh_token_model
from service_tests.test_workspace import WorkspaceFixture
from serviceauth.models import Application
from serviceauth.policy import set_grant
from identity.access import context_for
from siteos_conversations import api, configuration
from siteos_conversations.models import ChannelAccount, AccountBinding, Conversation, Message
from django.utils import timezone
from identity.models import Membership


ORIGIN = 'https://service.example.invalid'
RESOURCE = ORIGIN + '/api/v1/'
CALLBACK = 'https://website.example.invalid/conversations/callback/'


class AuthorizationTests(WorkspaceFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(ALLOWED_HOSTS=['service.example.invalid', 'testserver'],
            CONVERSATIONS_PUBLIC_URL=ORIGIN, OAUTH2_PROVIDER={**settings.OAUTH2_PROVIDER,
            'ALWAYS_RELOAD_OAUTHLIB_CORE': True, 'OIDC_ISS_ENDPOINT': ORIGIN + '/oauth',
            'OAUTH2_PROTECTED_RESOURCE_IDENTIFIER': RESOURCE}))
        self.secret = 'Synthetic-client-secret-for-protocol-tests-only'
        self.application = Application.objects.create(user=self.user, name='Synthetic BFF',
            client_id='synthetic-bff', client_secret=self.secret, client_type='confidential',
            authorization_grant_type='authorization-code', kind='delegated', redirect_uris=CALLBACK)
        self.grant = set_grant(self.context, application_id=self.application.pk,
            scopes=['workspaces.read', 'conversations.read', 'conversations.reply', 'conversations.assign'],
            all_inboxes=True, inbox_ids=[], enabled=True, expected_revision=0)
        self.person = Client(enforce_csrf_checks=True)
        self.person.force_login(self.user)
        self.anonymous = Client(enforce_csrf_checks=True)
        self.http = {'secure': True, 'HTTP_HOST': 'service.example.invalid'}
        self.verifier = 'synthetic-pkce-verifier-' + 'x' * 48

    def authorize(self, **changes):
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).decode().rstrip('=')
        data = {'response_type': 'code', 'client_id': self.application.client_id, 'redirect_uri': CALLBACK,
                'scope': 'workspaces.read conversations.read conversations.reply conversations.assign',
                'state': 'synthetic-state', 'resource': RESOURCE, 'code_challenge': challenge,
                'code_challenge_method': 'S256', **changes}
        page = self.person.get('/oauth/authorize/?' + urlencode(data), **self.http)
        if page.status_code != 200 or not page.context or not page.context.get('form'):
            return page
        token = self.person.cookies[settings.CSRF_COOKIE_NAME].value
        return self.person.post('/oauth/authorize/', {**data, 'allow': 'true', 'csrfmiddlewaretoken': token},
                                HTTP_ORIGIN=ORIGIN, **self.http)

    def exchange(self, code, **changes):
        basic = base64.b64encode((self.application.client_id + ':' + self.secret).encode()).decode()
        return self.anonymous.post('/oauth/token/', {'grant_type': 'authorization_code', 'code': code,
            'redirect_uri': CALLBACK, 'code_verifier': self.verifier, 'resource': RESOURCE, **changes},
            HTTP_AUTHORIZATION='Basic ' + basic, **self.http)

    def mint(self, **changes):
        response = self.authorize(**changes)
        self.assertEqual(response.status_code, 302)
        params = parse_qs(urlsplit(response['Location']).query)
        self.assertEqual(params.get('state'), ['synthetic-state'])
        self.assertIn('code', params, params)
        response = self.exchange(params['code'][0])
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def read(self, tokens, path=None, client=None):
        return (client or self.anonymous).get(path or self.api_root() + 'conversations/',
            HTTP_AUTHORIZATION='Bearer ' + tokens['access_token'], **self.http)

    def api_root(self):
        return f'/api/v1/workspaces/{self.workspace.pk}/'

    def test_authenticated_installation_identity_is_stable_and_exposes_no_health_secret(self):
        import uuid
        from identity.models import ServiceInstallation
        tokens = self.mint()
        url = '/api/v1/identity/'
        self.assertEqual(self.anonymous.get(url, **self.http).status_code, 401)
        headers = {'HTTP_AUTHORIZATION': 'Bearer ' + tokens['access_token'], **self.http}
        self.assertEqual(self.anonymous.get(url, **headers).status_code, 503)
        key = uuid.uuid4()
        ServiceInstallation.objects.create(operation_id=key, instance_id='synthetic-id-api',
            release_digest='a' * 64, fingerprint='b' * 64, workspace=self.workspace)
        with override_settings(CONVERSATIONS_INSTANCE_ID='synthetic-id-api', CONVERSATIONS_RELEASE_DIGEST='a' * 64,
                               CONVERSATIONS_HEALTH_TOKEN='never-expose-the-health-secret'):
            response = self.anonymous.get(url, **headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['instance_key'], str(key))
        self.assertNotIn('never-expose', response.content.decode())
        self.assertNotIn('fingerprint', response.content.decode())

    def test_real_pkce_exchange_hashes_secrets_and_authorizes_existing_commands(self):
        tokens = self.mint()
        self.assertEqual(tokens['token_type'].lower(), 'bearer')
        self.assertLessEqual(tokens['expires_in'], 300)
        row = get_access_token_model().objects.get(token_checksum=hashlib.sha256(tokens['access_token'].encode()).hexdigest())
        self.assertEqual(row.token, '')
        self.assertEqual(row.resource, [RESOURCE])
        self.assertEqual(get_refresh_token_model().objects.get().token, '')
        self.application.refresh_from_db()
        self.assertNotEqual(self.application.client_secret, self.secret)
        self.assertEqual(self.read(tokens).json()['pagination']['total'], 1)
        response = self.anonymous.post(self.api_root() + f'conversations/{self.thread.pk}/notes/',
            {'body': 'Delegated internal note', 'expected_revision': self.thread.revision},
            content_type='application/json', HTTP_AUTHORIZATION='Bearer ' + tokens['access_token'],
            HTTP_IDEMPOTENCY_KEY='delegated-note', **self.http)
        self.assertEqual(response.status_code, 200, response.content)

    def test_wrong_redirect_and_missing_or_plain_pkce_do_not_issue_code(self):
        for changes in ({'redirect_uri': CALLBACK.replace('callback/', 'other/')},
                        {'code_challenge': ''}, {'code_challenge_method': 'plain'}):
            with self.subTest(changes=changes):
                response = self.authorize(**changes)
                self.assertNotIn('code', parse_qs(urlsplit(response.headers.get('Location', '')).query))
        self.assertEqual(get_access_token_model().objects.count(), 0)

    def test_authorization_code_cannot_be_reused_and_wrong_verifier_fails(self):
        response = self.authorize()
        code = parse_qs(urlsplit(response['Location']).query)['code'][0]
        self.assertEqual(self.exchange(code, code_verifier='wrong-' + 'z' * 60).status_code, 400)
        self.assertEqual(self.exchange(code).status_code, 200)
        self.assertEqual(self.exchange(code).status_code, 400)

    def test_invalid_bearer_never_falls_back_to_cookie_and_query_tokens_are_rejected(self):
        response = self.client.get(self.api_root() + 'conversations/', HTTP_AUTHORIZATION='Bearer invalid', **self.http)
        self.assertEqual(response.status_code, 401)
        tokens = self.mint()
        response = self.client.get(self.api_root() + 'conversations/?access_token=' + tokens['access_token'], **self.http)
        self.assertEqual(response.status_code, 400)
        self.assertNotIn(tokens['access_token'], response.content.decode())

    def test_wrong_resource_is_refused_at_issuance_and_cross_workspace_is_forbidden(self):
        response = self.authorize(resource='https://another.example.invalid/api/v1/')
        self.assertNotIn('code', parse_qs(urlsplit(response.headers.get('Location', '')).query))
        tokens = self.mint()
        self.assertEqual(self.read(tokens, f'/api/v1/workspaces/{self.other.pk}/conversations/').status_code, 403)

    def test_grant_disable_and_reenable_cannot_revive_old_tokens(self):
        tokens = self.mint()
        self.assertEqual(self.read(tokens).status_code, 200)
        grant = set_grant(self.context, application_id=self.application.pk, scopes=self.grant.scopes,
            all_inboxes=True, inbox_ids=[], enabled=False, expected_revision=self.grant.revision)
        self.assertIn(self.read(tokens).status_code, (401, 403))
        set_grant(self.context, application_id=self.application.pk, scopes=grant.scopes,
            all_inboxes=True, inbox_ids=[], enabled=True, expected_revision=grant.revision)
        self.assertIn(self.read(tokens).status_code, (401, 403))

    def test_restricted_connection_limits_admin_lists_objects_events_and_configuration(self):
        other_inbox = configuration.create_inbox(self.context, name='Other inbox', idempotency_key='second-inbox')
        account = configuration.create_account(self.context, inbox_id=other_inbox.pk, name='Other account',
            channel='fixture', idempotency_key='second-account')
        original = AccountBinding.objects.get(account=self.account)
        binding = AccountBinding.objects.create(account=account, connection=original.connection,
            sequence=1, provider_scope='other-inbox')
        ChannelAccount.objects.filter(pk=account.pk).update(active_binding=binding, state='ready', receive_enabled=True)
        hidden = api.ingest_message(site_id=self.workspace.pk, account_id=account.pk, binding_id=binding.pk,
            external_event_id='outside-grant', external_contact_id='other-customer', display_name='Must not be visible',
            body='Outside the connection grant', occurred_at=timezone.now()).conversation
        scopes = self.grant.scopes + ['conversations.manage', 'conversations.admin', 'events.read']
        self.grant = set_grant(self.context, application_id=self.application.pk, scopes=scopes,
            all_inboxes=False, inbox_ids=[self.inbox.pk], enabled=True, expected_revision=self.grant.revision)
        self.user.is_superuser = True
        self.user.save(update_fields=['is_superuser'])
        tokens = self.mint(scope=' '.join(scopes))
        self.assertEqual(self.read(tokens).json()['pagination']['total'], 1)
        self.assertEqual(self.read(tokens, self.api_root() + f'conversations/{hidden.pk}/').status_code, 404)
        for path in ('accounts/', 'inboxes/'):
            result = self.read(tokens, self.api_root() + path)
            self.assertEqual([v['id'] for v in result.json()['results']],
                             [self.account.pk] if path == 'accounts/' else [self.inbox.pk])
        events = self.read(tokens, self.api_root() + 'events/').json()['results']
        self.assertNotIn(hidden.pk, [event['conversation_id'] for event in events])
        response = self.anonymous.post(self.api_root() + 'inboxes/', {'name': 'Must not create'},
            content_type='application/json', HTTP_IDEMPOTENCY_KEY='restricted-create',
            HTTP_AUTHORIZATION='Bearer ' + tokens['access_token'], **self.http)
        self.assertEqual(response.status_code, 403)

    def test_refresh_rotates_without_repeating_resource_and_replay_revokes_family(self):
        tokens = self.mint()
        basic = base64.b64encode((self.application.client_id + ':' + self.secret).encode()).decode()
        payload = {'grant_type': 'refresh_token', 'refresh_token': tokens['refresh_token']}
        response = self.anonymous.post('/oauth/token/', payload, HTTP_AUTHORIZATION='Basic ' + basic, **self.http)
        self.assertEqual(response.status_code, 200, response.content)
        renewed = response.json()
        self.assertNotEqual(tokens['refresh_token'], renewed['refresh_token'])
        self.assertEqual(self.read(renewed).status_code, 200)
        replay = self.anonymous.post('/oauth/token/', payload, HTTP_AUTHORIZATION='Basic ' + basic, **self.http)
        self.assertEqual(replay.status_code, 400)
        self.assertEqual(self.read(renewed).status_code, 401)

    def test_machine_credentials_have_no_person_and_cannot_run_person_commands(self):
        machine = Application.objects.create(user=self.user, name='Synthetic machine', client_id='synthetic-machine',
            client_secret=self.secret, client_type='confidential', authorization_grant_type='client-credentials', kind='machine')
        set_grant(self.context, application_id=machine.pk, scopes=['workspaces.read', 'events.read', 'panels.read'],
            all_inboxes=False, inbox_ids=[self.inbox.pk], enabled=True, expected_revision=0)
        basic = base64.b64encode((machine.client_id + ':' + self.secret).encode()).decode()
        response = self.anonymous.post('/oauth/token/', {'grant_type': 'client_credentials',
            'scope': 'workspaces.read events.read panels.read', 'resource': RESOURCE},
            HTTP_AUTHORIZATION='Basic ' + basic, **self.http)
        self.assertEqual(response.status_code, 200, response.content)
        tokens = response.json()
        row = get_access_token_model().objects.get(application=machine)
        self.assertIsNone(row.user_id)
        self.assertEqual(row.token, '')
        listing = self.read(tokens, '/api/v1/workspaces/')
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.json()['principal']['kind'], 'machine')
        self.assertEqual([v['id'] for v in listing.json()['results']], [self.workspace.pk])
        for suffix in ('panel/', 'events/'):
            self.assertEqual(self.read(tokens, self.api_root() + suffix).status_code, 200)
        self.assertEqual(self.read(tokens).status_code, 403)
        response = self.anonymous.post(self.api_root() + f'conversations/{self.thread.pk}/notes/',
            {'body': 'Must never be impersonated', 'expected_revision': self.thread.revision},
            content_type='application/json', HTTP_IDEMPOTENCY_KEY='machine-not-a-person',
            HTTP_AUTHORIZATION='Bearer ' + tokens['access_token'], HTTP_X_USER_ID=str(self.user.pk), **self.http)
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Message.objects.filter(body='Must never be impersonated').exists())

    def test_workspace_discovery_does_not_expose_an_ungranted_membership(self):
        Membership.objects.create(user=self.user, workspace=self.other, role='admin')
        tokens = self.mint()
        response = self.read(tokens, '/api/v1/workspaces/')
        self.assertEqual([v['id'] for v in response.json()['results']], [self.workspace.pk])

    def test_oidc_code_returns_stable_uuid_subject_and_verifiable_issuer_audience_nonce(self):
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.hazmat.primitives.serialization import Encoding, PrivateFormat, NoEncryption
        from jwcrypto import jwt, jwk
        from serviceauth.models import PersonSubject
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        pem = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()
        self.application.algorithm = 'RS256'
        self.application.save(update_fields=['algorithm'])
        self.grant = set_grant(self.context, application_id=self.application.pk, scopes=self.grant.scopes + ['openid'],
            all_inboxes=True, inbox_ids=[], enabled=True, expected_revision=self.grant.revision)
        with override_settings(OAUTH2_PROVIDER={**settings.OAUTH2_PROVIDER, 'OIDC_ENABLED': True,
                                                'OIDC_RSA_PRIVATE_KEY': pem}):
            tokens = self.mint(scope=' '.join(self.grant.scopes), nonce='synthetic-oidc-nonce')
            public = self.anonymous.get('/oauth/.well-known/jwks.json', **self.http).json()
            keys = jwk.JWKSet.from_json(json.dumps(public))
            verified = jwt.JWT(jwt=tokens['id_token'], key=keys,
                check_claims={'iss': ORIGIN + '/oauth', 'aud': self.application.client_id, 'nonce': 'synthetic-oidc-nonce'})
            claims = json.loads(verified.claims)
            self.assertEqual(claims['sub'], str(PersonSubject.objects.get(user=self.user).key))
            self.assertNotEqual(claims['sub'], str(self.user.pk))
            self.assertEqual(self.read(tokens, '/api/v1/workspaces/').status_code, 200)
            response = self.anonymous.get('/oauth/userinfo/', HTTP_AUTHORIZATION='Bearer ' + tokens['access_token'], **self.http)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()['sub'], claims['sub'])
            self.assertEqual(self.read({'access_token': tokens['id_token']}).status_code, 401)
            metadata = self.anonymous.get('/oauth/.well-known/openid-configuration', **self.http).json()
            self.assertEqual(metadata['issuer'], ORIGIN + '/oauth')
            self.assertEqual(metadata['id_token_signing_alg_values_supported'], ['RS256'])

    def test_expiry_role_reduction_and_revocation_invalidate_a_previously_built_context(self):
        from datetime import timedelta
        from serviceauth.context import context_for_token
        tokens = self.mint()
        row = get_access_token_model().objects.get()
        old_context = context_for_token(row, self.workspace.pk)
        self.member.role = 'viewer'
        self.member.save(update_fields=['role'])
        self.assertEqual(self.read(tokens).status_code, 200)
        with self.assertRaises(PermissionDenied):
            api.add_note(old_context, self.thread.pk, body='Must not commit after role reduction',
                expected_revision=self.thread.revision, idempotency_key='role-reduction')
        get_access_token_model().objects.filter(pk=row.pk).update(expires=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.read(tokens).status_code, 401)
        self.assertFalse(Message.objects.filter(body='Must not commit after role reduction').exists())

    def test_secret_rotation_and_enable_changes_do_not_revive_old_credentials(self):
        from serviceauth.policy import update_client
        tokens = self.mint()
        self.application.refresh_from_db()
        result = update_client(self.context, application_id=self.application.pk,
            expected_revision=self.application.authorization_revision, rotate_secret=True)
        self.assertNotEqual(result['client_secret'], self.secret)
        self.assertEqual(self.read(tokens).status_code, 401)
        response = self.authorize()
        code = parse_qs(urlsplit(response['Location']).query)['code'][0]
        self.assertEqual(self.exchange(code).status_code, 401)
        self.secret = result['client_secret']
        self.assertEqual(self.exchange(code).status_code, 200)
        fresh = self.mint()
        application = result['application']
        disabled = update_client(self.context, application_id=application.pk,
            expected_revision=application.authorization_revision, enabled=False)['application']
        self.assertEqual(self.read(fresh).status_code, 401)
        update_client(self.context, application_id=application.pk,
            expected_revision=disabled.authorization_revision, enabled=True)
        self.assertEqual(self.read(fresh).status_code, 401)

    def test_client_specific_standard_revoke_invalidates_refresh_partner(self):
        tokens = self.mint()
        other = Application.objects.create(user=self.user, client_id='other-client', client_secret=self.secret,
            client_type='confidential', authorization_grant_type='authorization-code', kind='delegated', redirect_uris=CALLBACK)
        foreign_basic = base64.b64encode((other.client_id + ':' + self.secret).encode()).decode()
        response = self.anonymous.post('/oauth/revoke_token/', {'token': tokens['access_token']},
            HTTP_AUTHORIZATION='Basic ' + foreign_basic, **self.http)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.read(tokens).status_code, 200)
        basic = base64.b64encode((self.application.client_id + ':' + self.secret).encode()).decode()
        response = self.anonymous.post('/oauth/revoke_token/', {'token': tokens['access_token']},
            HTTP_AUTHORIZATION='Basic ' + basic, **self.http)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.read(tokens).status_code, 401)
        response = self.anonymous.post('/oauth/token/', {'grant_type': 'refresh_token',
            'refresh_token': tokens['refresh_token']}, HTTP_AUTHORIZATION='Basic ' + basic, **self.http)
        self.assertEqual(response.status_code, 400)

    def test_standard_metadata_and_origin_validation_do_not_use_an_alias_host(self):
        response = self.anonymous.get('/.well-known/oauth-authorization-server/oauth', **self.http)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['issuer'], ORIGIN + '/oauth')
        wrong = self.anonymous.get('/oauth/.well-known/oauth-authorization-server', secure=True, HTTP_HOST='testserver')
        self.assertEqual(wrong.status_code, 400)

    def test_assignment_scope_does_not_need_the_content_reply_scope(self):
        tokens = self.mint(scope='workspaces.read conversations.read conversations.assign')
        response = self.anonymous.post(self.api_root() + f'conversations/{self.thread.pk}/claim/',
            {'expected_revision': self.thread.revision}, content_type='application/json',
            HTTP_IDEMPOTENCY_KEY='claim-without-reply', HTTP_AUTHORIZATION='Bearer ' + tokens['access_token'], **self.http)
        self.assertEqual(response.status_code, 200)
        self.thread.refresh_from_db()
        self.assertEqual(self.thread.owner_id, self.user.pk)

    def test_configuration_creation_obeys_the_connection_write_fence(self):
        from unittest.mock import patch
        from serviceauth.context import context_for_token
        from siteos_conversations.models import Inbox
        scopes = self.grant.scopes + ['conversations.admin']
        self.grant = set_grant(self.context, application_id=self.application.pk, scopes=scopes,
            all_inboxes=True, inbox_ids=[], enabled=True, expected_revision=self.grant.revision)
        self.mint(scope=' '.join(scopes))
        context = context_for_token(get_access_token_model().objects.get(), self.workspace.pk)
        before = Inbox.objects.count()
        with patch('serviceauth.context.DelegatedContext.authorize_configuration_write',
                   side_effect=PermissionDenied('Connection revoked before write')):
            with self.assertRaises(PermissionDenied):
                configuration.create_inbox(context, name='Must not commit', idempotency_key='config-write-fence')
        self.assertEqual(Inbox.objects.count(), before)

    def test_openapi_describes_both_protocol_flows_and_keeps_machine_writes_closed(self):
        tokens = self.mint()
        schema = self.read(tokens, '/api/v1/openapi.json').json()
        security = schema['components']['securitySchemes']
        self.assertIn('authorizationCode', security['personOAuth']['flows'])
        self.assertIn('clientCredentials', security['machineOAuth']['flows'])
        note = schema['paths']['/api/v1/workspaces/{workspace_id}/conversations/{conversation_id}/notes/']['post']
        self.assertNotIn('machineOAuth', str(note['security']))
        panel = schema['paths']['/api/v1/workspaces/{workspace_id}/panel/']['get']
        self.assertIn({'machineOAuth': ['panels.read']}, panel['security'])
        csrf = next(p for p in note['parameters'] if p['name'] == 'X-CSRFToken')
        self.assertFalse(csrf['required'])


class AuthorizationConfigTests(SimpleTestCase):
    def test_invalid_private_signing_key_is_rejected_without_echoing_secret(self):
        from serviceauth.config import provider_settings
        secret = 'invalid-private-signing-key-must-not-be-echoed'
        with self.assertRaises(ImproperlyConfigured) as caught:
            provider_settings(ORIGIN, secret)
        self.assertNotIn(secret, str(caught.exception))
