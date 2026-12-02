import base64
import hashlib
import json
import time
import uuid
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch
from django.test import SimpleTestCase
from joserfc import jwt
from joserfc.jwk import RSAKey
from pluginhost.service_connections.transport import Response


ORIGIN = 'https://service.example.invalid'
CALLBACK = 'https://website.example.invalid/admin/conversations/callback/'


class ServiceProviderTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.key = RSAKey.generate_key(3072, parameters={'kid': 'synthetic-key'})
        cls.subject = str(uuid.uuid4())

    def provider(self):
        from pluginhost.service_connections.provider import Provider
        from pluginhost.service_connections.transport import Endpoint
        return Provider(Endpoint(ORIGIN), client_id='synthetic-client', client_secret='synthetic-client-secret',
                        callback_uri=CALLBACK)

    def id_token(self, **changes):
        claims = {'iss': ORIGIN + '/oauth', 'aud': 'synthetic-client', 'sub': self.subject,
                  'iat': int(time.time()), 'exp': int(time.time()) + 300, 'nonce': 'synthetic-nonce', **changes}
        return jwt.encode({'alg': 'RS256', 'kid': 'synthetic-key'}, claims, self.key)

    def metadata(self, **changes):
        return {'issuer': ORIGIN + '/oauth', 'authorization_endpoint': ORIGIN + '/oauth/authorize/',
                'token_endpoint': ORIGIN + '/oauth/token/', 'jwks_uri': ORIGIN + '/oauth/.well-known/jwks.json',
                'id_token_signing_alg_values_supported': ['RS256'], **changes}

    def remote(self, method, path, **kwargs):
        if path == '/oauth/.well-known/openid-configuration':
            return Response(200, {}, json.dumps(self.metadata()).encode())
        if path == '/oauth/.well-known/jwks.json':
            return Response(200, {}, json.dumps({'keys': [self.key.as_dict(private=False)]}).encode())
        if path == '/oauth/token/':
            self.assertEqual(method, 'POST')
            posted = parse_qs(kwargs['body'].decode())
            self.assertEqual(posted['resource'], [ORIGIN + '/api/v1/'])
            self.assertNotIn('client_secret', posted)
            return Response(200, {'content-type': 'application/json'}, json.dumps({'access_token': 'a' * 40,
                'refresh_token': 'r' * 40, 'token_type': 'Bearer', 'expires_in': 300,
                'scope': 'openid workspaces.read', 'id_token': self.id_token()}).encode())
        raise AssertionError('Unapproved test request')

    def test_standard_library_generates_s256_nonce_and_fixed_resource(self):
        provider = self.provider()
        uri = provider.authorize(state='state-123', verifier='v' * 64, nonce='synthetic-nonce',
                                 scopes=['openid', 'workspaces.read'])
        parsed = urlsplit(uri)
        self.assertEqual(parsed.netloc, 'service.example.invalid')
        values = parse_qs(parsed.query)
        self.assertEqual(values['redirect_uri'], [CALLBACK])
        self.assertEqual(values['code_challenge_method'], ['S256'])
        expected = base64.urlsafe_b64encode(hashlib.sha256(('v' * 64).encode()).digest()).decode().rstrip('=')
        self.assertEqual(values['code_challenge'], [expected])
        self.assertEqual(values['resource'], [ORIGIN + '/api/v1/'])

    def test_actual_oauth_client_parses_token_and_validates_signed_id_token(self):
        provider = self.provider()
        with patch.object(provider.transport, 'request', side_effect=self.remote):
            result = provider.exchange(response_url=CALLBACK + '?code=synthetic-code&state=state-123',
                state='state-123', verifier='v' * 64, nonce='synthetic-nonce', scopes=['openid', 'workspaces.read'])
        self.assertEqual(result['subject'], self.subject)
        self.assertEqual(result['tokens']['access_token'], 'a' * 40)

    def test_id_token_rejects_wrong_issuer_audience_nonce_time_and_subject(self):
        from pluginhost.service_connections.provider import ProviderError
        provider = self.provider()
        for changes in ({'iss': 'https://other.example.invalid/oauth'}, {'aud': 'other-client'},
                        {'nonce': 'another-nonce'}, {'exp': int(time.time()) - 300}, {'sub': ''}):
            with self.subTest(changes=tuple(changes)), patch.object(provider.transport, 'request', side_effect=self.remote):
                with self.assertRaises(ProviderError):
                    provider.identity({'id_token': self.id_token(**changes), 'access_token': 'a' * 40}, 'synthetic-nonce')

    def test_id_token_rejects_untrusted_signature_even_with_same_kid(self):
        from pluginhost.service_connections.provider import ProviderError
        bad_key = RSAKey.generate_key(3072, parameters={'kid': 'synthetic-key'})
        token = jwt.encode({'alg': 'RS256', 'kid': 'synthetic-key'}, {'iss': ORIGIN + '/oauth',
            'aud': 'synthetic-client', 'sub': self.subject, 'iat': int(time.time()),
            'exp': int(time.time()) + 300, 'nonce': 'synthetic-nonce'}, bad_key)
        provider = self.provider()
        with patch.object(provider.transport, 'request', side_effect=self.remote), self.assertRaises(ProviderError):
            provider.identity({'id_token': token, 'access_token': 'a' * 40}, 'synthetic-nonce')

    def test_metadata_cannot_change_issuer_or_send_client_secret_elsewhere(self):
        from pluginhost.service_connections.provider import ProviderError
        provider = self.provider()
        for change in ({'issuer': 'https://other.example.invalid/oauth'},
                       {'token_endpoint': 'https://other.example.invalid/token/'},
                       {'jwks_uri': 'http://169.254.169.254/'}):
            with self.subTest(change=tuple(change)), patch.object(provider.transport, 'request',
                    return_value=Response(200, {}, json.dumps(self.metadata(**change)).encode())):
                with self.assertRaises(ProviderError):
                    provider.metadata()

    def test_callback_state_duplicates_or_wrong_callback_are_rejected_before_network(self):
        from pluginhost.service_connections.provider import ProviderError
        provider = self.provider()
        urls = [CALLBACK + '?code=c&state=wrong', CALLBACK + '?code=c&state=state-123&state=state-123',
                CALLBACK.replace('/callback/', '/other/') + '?code=c&state=state-123',
                CALLBACK + '?code=c&state=state-123&access_token=leaked']
        for url in urls:
            with self.subTest(url=url), patch.object(provider.transport, 'request') as remote:
                with self.assertRaises(ProviderError):
                    provider.exchange(response_url=url, state='state-123', verifier='v' * 64,
                        nonce='synthetic-nonce', scopes=['openid', 'workspaces.read'])
                remote.assert_not_called()

    def test_scope_expansion_invalid_type_and_missing_refresh_are_rejected(self):
        from pluginhost.service_connections.provider import ProviderError
        provider = self.provider()
        basic = {'access_token': 'a' * 40, 'refresh_token': 'r' * 40, 'token_type': 'Bearer', 'expires_in': 300,
                 'scope': 'openid workspaces.read'}
        for change in ({'scope': 'openid workspaces.read conversations.reply'}, {'token_type': 'MAC'},
                       {'refresh_token': ''}, {'expires_in': -10}):
            with self.subTest(change=tuple(change)), self.assertRaises(ProviderError):
                provider.tokens({**basic, **change}, ['openid', 'workspaces.read'])
