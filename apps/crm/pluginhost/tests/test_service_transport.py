import base64
import socket
from unittest.mock import patch
from django.test import SimpleTestCase, override_settings


KEYS = {'new': base64.b64encode(b'n' * 32).decode(), 'old': base64.b64encode(b'o' * 32).decode()}


class ServiceTransportTests(SimpleTestCase):
    def endpoint(self, *args, **kwargs):
        from pluginhost.service_connections.transport import Endpoint
        return Endpoint(*args, **kwargs)

    def test_root_origin_rejects_paths_credentials_queries_and_nonhttps(self):
        from pluginhost.service_connections.transport import ConnectionError
        for raw in ('http://service.example.invalid', 'https://u:p@service.example.invalid',
                    'https://service.example.invalid/path', 'https://service.example.invalid/?token=x',
                    'https://service.example.invalid/#fragment', 'https://service.example.invalid\r\nX: y'):
            with self.subTest(raw=raw), self.assertRaises(ConnectionError):
                self.endpoint(raw)
        self.assertEqual(self.endpoint('https://SERVICE.example.invalid/').origin, 'https://service.example.invalid')

    def test_all_resolved_addresses_are_checked_and_private_requires_deployment_allowance(self):
        from pluginhost.service_connections.transport import ConnectionError
        rows = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (ip, 443)) for ip in ('93.184.216.34', '10.1.2.3')]
        with patch('socket.getaddrinfo', return_value=rows):
            with self.assertRaises(ConnectionError):
                self.endpoint('https://service.example.invalid').addresses()
            self.assertEqual(len(self.endpoint('https://service.example.invalid', private_networks=['10.1.2.0/24']).addresses()), 2)

    def test_linklocal_metadata_unspecified_multicast_and_mapped_loopback_are_not_public(self):
        from pluginhost.service_connections.transport import ConnectionError
        for ip in ('169.254.169.254', '100.100.100.200', '0.0.0.0', '224.0.0.1', '::ffff:127.0.0.1', 'fd00:ec2::254'):
            family = socket.AF_INET6 if ':' in ip else socket.AF_INET
            with self.subTest(ip=ip), patch('socket.getaddrinfo', return_value=[(family, socket.SOCK_STREAM, 6, '', (ip, 443))]):
                with self.assertRaises(ConnectionError):
                    self.endpoint('https://service.example.invalid').addresses()

    def test_plain_http_is_only_explicit_approved_loopback(self):
        from pluginhost.service_connections.transport import ConnectionError
        with self.assertRaises(ConnectionError):
            self.endpoint('http://10.1.2.3', private_networks=['10.0.0.0/8'], allow_loopback_http=True)
        value = self.endpoint('http://127.0.0.1:12345', private_networks=['127.0.0.1/32'], allow_loopback_http=True)
        self.assertEqual(value.addresses(), ['127.0.0.1'])

    def test_transport_pins_validated_address_but_tls_verifies_original_hostname(self):
        from pluginhost.service_connections.transport import Transport
        endpoint = self.endpoint('https://service.example.invalid', private_networks=['10.1.2.3/32'])
        rows = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('10.1.2.3', 443))]
        with patch('socket.getaddrinfo', return_value=rows):
            connection = Transport(endpoint).connection()
        self.assertEqual(connection.host, 'service.example.invalid')
        self.assertTrue(connection._context.check_hostname)
        self.assertEqual(connection._context.verify_mode, 2)
        with patch('socket.create_connection') as create:
            connection._create_connection(('service.example.invalid', 443), 10)
        self.assertEqual(create.call_args.args[0], ('10.1.2.3', 443))

    def test_request_rejects_redirects_oversize_and_cross_origin_before_forwarding(self):
        from pluginhost.service_connections.transport import Transport, ConnectionError
        transport = Transport(self.endpoint('https://service.example.invalid'))
        for path in ('https://evil.example.invalid/', '//evil.example.invalid/', '/oauth/token/\r\nX: y'):
            with self.assertRaises(ConnectionError):
                transport.request('GET', path)
        with patch.object(transport, 'connection') as factory:
            response = factory.return_value.getresponse.return_value
            response.status = 302
            response.getheaders.return_value = [('Location', 'http://169.254.169.254/')]
            with self.assertRaises(ConnectionError):
                transport.request('GET', '/oauth/.well-known/openid-configuration')
            response.status = 200
            response.getheaders.return_value = [('Content-Length', str(2 * 1024**2))]
            with self.assertRaises(ConnectionError):
                transport.request('GET', '/oauth/jwks/')
            response.read.assert_not_called()

    def test_json_rejects_duplicate_keys_and_nonfinite_values(self):
        from pluginhost.service_connections.transport import parse_json, ConnectionError
        for body in (b'{"issuer":"good","issuer":"bad"}', b'{"n":NaN}', b'[]'):
            with self.assertRaises(ConnectionError):
                parse_json(body)

    def test_deployment_config_is_optional_and_normalizes_only_explicit_network_policies(self):
        import json
        from pluginhost.service_connections.configuration import deployment_config
        self.assertEqual(deployment_config({})['SITEOS_SERVICE_CONNECTOR_KEYS'], {})
        config = deployment_config({'SITEOS_SERVICE_CONNECTOR_KEYS_JSON': json.dumps(KEYS),
            'SITEOS_SERVICE_CONNECTOR_ACTIVE_KEY': 'new', 'SITEOS_SERVICE_NETWORK_POLICIES_JSON': json.dumps({
                'https://SERVICE.example.invalid/': {'private_networks': ['10.1.2.0/24']}})})
        self.assertIn('https://service.example.invalid', config['SITEOS_SERVICE_NETWORK_POLICIES'])
        self.assertNotIn('allow_loopback_http', config['SITEOS_SERVICE_NETWORK_POLICIES']['https://service.example.invalid'])

    def test_invalid_config_never_echoes_key_material_or_accepts_unknown_policy_flags(self):
        import json
        from pluginhost.service_connections.configuration import deployment_config, ConfigurationError
        for env in ({'SITEOS_SERVICE_CONNECTOR_KEYS_JSON': '{never-echo-secret'},
                    {'SITEOS_SERVICE_CONNECTOR_KEYS_JSON': json.dumps(KEYS), 'SITEOS_SERVICE_CONNECTOR_ACTIVE_KEY': 'absent'},
                    {'SITEOS_SERVICE_NETWORK_POLICIES_JSON': json.dumps({'https://service.example.invalid': {'verify_tls': False}})}):
            with self.assertRaises(ConfigurationError) as caught:
                deployment_config(env)
            self.assertNotIn('never-echo-secret', str(caught.exception))


@override_settings(SITEOS_SERVICE_CONNECTOR_KEYS=KEYS, SITEOS_SERVICE_CONNECTOR_ACTIVE_KEY='new')
class ConnectorSecretsTests(SimpleTestCase):
    def test_ciphertext_binds_context_and_purpose_and_contains_no_plain_secret(self):
        from pluginhost.service_connections.secrets import seal, unseal, SecretError
        body = seal({'refresh_token': 'synthetic-only-refresh'}, 'plugin:site:connection:user:token')
        self.assertNotIn(b'synthetic-only-refresh', body)
        self.assertEqual(unseal(body, 'plugin:site:connection:user:token')['refresh_token'], 'synthetic-only-refresh')
        with self.assertRaises(SecretError):
            unseal(body, 'plugin:site:connection:another-user:token')
        with self.assertRaises(SecretError):
            unseal(body, 'plugin:site:connection:user:client-secret')

    def test_rotation_reads_old_key_and_writes_current_without_regenerating(self):
        from pluginhost.service_connections.secrets import seal, unseal, SecretError
        with override_settings(SITEOS_SERVICE_CONNECTOR_ACTIVE_KEY='old'):
            old = seal({'value': 'synthetic'}, 'context')
        self.assertEqual(unseal(old, 'context'), {'value': 'synthetic'})
        with override_settings(SITEOS_SERVICE_CONNECTOR_KEYS={'new': KEYS['new']}), self.assertRaises(SecretError):
            unseal(old, 'context')

    def test_missing_invalid_or_django_key_reuse_fails_without_secret_echo(self):
        from pluginhost.service_connections.secrets import seal, SecretError
        for keys in ({}, {'new': 'bad-encoded-value'}, {'new': base64.b64encode(b'short').decode()}):
            with override_settings(SITEOS_SERVICE_CONNECTOR_KEYS=keys), self.assertRaises(SecretError) as caught:
                seal({'secret': 'never-echo-this'}, 'context')
            self.assertNotIn('never-echo-this', str(caught.exception))
        with override_settings(SECRET_KEY=KEYS['new']), self.assertRaises(SecretError):
            seal({'value': 'synthetic'}, 'context')

    def test_tampered_ciphertext_never_returns_partial_content(self):
        from pluginhost.service_connections.secrets import seal, unseal, SecretError
        body = bytearray(seal({'value': 'synthetic'}, 'context'))
        body[-10] ^= 1
        with self.assertRaises(SecretError):
            unseal(bytes(body), 'context')
