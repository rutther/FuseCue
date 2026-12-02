"""Authlib OAuth client + vetted OIDC claims, using only the pinned transport."""
import hmac
import time
from urllib.parse import parse_qsl, urlsplit
from authlib.integrations.requests_client import OAuth2Session
from authlib.oidc.core import CodeIDToken
from joserfc import jwt
from joserfc.jwk import KeySet
from joserfc.jws import JWSRegistry
from joserfc.errors import JoseError
from requests import Response as RequestsResponse
from requests.adapters import BaseAdapter
from django.views.decorators.debug import sensitive_variables
from .transport import Transport, ConnectionError, parse_json


class ProviderError(ValueError):
    pass


class _Response(RequestsResponse):
    def json(self, **kwargs):
        return parse_json(self.content)


class _Adapter(BaseAdapter):
    def __init__(self, transport):
        self.transport = transport

    def send(self, request, **kwargs):
        parsed = urlsplit(request.url)
        if (parsed.scheme + '://' + parsed.netloc != self.transport.endpoint.origin
                or parsed.username is not None or parsed.fragment
                or not parsed.path.startswith(('/oauth/', '/api/v1/'))):
            raise ProviderError('客户端请求偏离了已批准的服务。')
        path = parsed.path + ('?' + parsed.query if parsed.query else '')
        body = request.body or b''
        if isinstance(body, str):
            body = body.encode()
        value = self.transport.request(request.method, path, body=body, headers=dict(request.headers))
        response = _Response()
        response.status_code, response._content = value.status, value.body
        response.headers.update(value.headers)
        response.url, response.request = request.url, request
        return response

    def close(self):
        pass


class Provider:
    def __init__(self, endpoint, *, client_id, client_secret, callback_uri):
        self.endpoint, self.transport = endpoint, Transport(endpoint)
        self.client_id, self.client_secret, self.callback_uri = client_id, client_secret, callback_uri
        self.issuer = endpoint.origin + '/oauth'
        self.resource = endpoint.origin + '/api/v1/'

    def session(self, **kwargs):
        value = OAuth2Session(self.client_id, self.client_secret,
            redirect_uri=self.callback_uri, code_challenge_method='S256',
            token_endpoint_auth_method='client_secret_basic', **kwargs)
        value.trust_env = False
        adapter = _Adapter(self.transport)
        value.mount('https://', adapter)
        value.mount('http://', adapter)
        return value

    def metadata(self):
        value = self.transport.request('GET', '/oauth/.well-known/openid-configuration')
        try:
            data = value.json()
            if (value.status != 200 or data.get('issuer') != self.issuer
                    or data.get('authorization_endpoint') != self.endpoint.origin + '/oauth/authorize/'
                    or data.get('token_endpoint') != self.endpoint.origin + '/oauth/token/'
                    or data.get('jwks_uri') != self.endpoint.origin + '/oauth/.well-known/jwks.json'
                    or 'RS256' not in data.get('id_token_signing_alg_values_supported', [])):
                raise ValueError()
            return data
        except (ValueError, TypeError, KeyError, ConnectionError):
            raise ProviderError('服务身份与固定标准端点不匹配。') from None

    def authorize(self, *, state, verifier, nonce, scopes):
        with self.session(scope=scopes, state=state) as session:
            url, returned_state = session.create_authorization_url(self.endpoint.origin + '/oauth/authorize/',
                state=state, code_verifier=verifier, nonce=nonce, resource=self.resource)
            if returned_state != state:
                raise ProviderError('授权请求状态不匹配。')
            return url

    @sensitive_variables()
    def identity(self, token, nonce, *, refresh=False):
        try:
            self.metadata()
            response = self.transport.request('GET', '/oauth/.well-known/jwks.json')
            document = response.json()
            if response.status != 200 or not isinstance(document.get('keys'), list) or not 1 <= len(document['keys']) <= 10:
                raise ValueError()
            keys = KeySet.import_key_set(document)
            # This service uses RSA >=3072. Never trust algorithms advertised
            # by a token, or fetch jku/x5u addresses from an untrusted header.
            for key in keys.keys:
                if key.key_type != 'RSA' or key.public_key.key_size < 3072:
                    raise ValueError()
            decoded = jwt.decode(token['id_token'], key=keys,
                                 registry=JWSRegistry(algorithms=['RS256']))
            claims = CodeIDToken(decoded.claims, decoded.header,
                {'iss': {'essential': True, 'value': self.issuer}},
                {'client_id': self.client_id, 'nonce': None if refresh else nonce, 'access_token': token['access_token']})
            claims.validate(leeway=15)
            if refresh and 'nonce' in claims and claims['nonce'] != nonce:
                raise ValueError()
            subject = claims.get('sub')
            if not isinstance(subject, str) or not 1 <= len(subject) <= 255:
                raise ValueError()
            return subject
        except (ValueError, TypeError, KeyError, AttributeError, JoseError, ConnectionError):
            raise ProviderError('服务身份令牌校验失败；请重新授权。') from None

    @sensitive_variables()
    def tokens(self, token, requested_scopes):
        try:
            access, refresh = token['access_token'], token['refresh_token']
            scopes = token.get('scope', ' '.join(requested_scopes)).split()
            expires = token['expires_in']
            if (not isinstance(access, str) or not 16 <= len(access) <= 4096
                    or not isinstance(refresh, str) or not 16 <= len(refresh) <= 4096
                    or not isinstance(token.get('token_type'), str) or token['token_type'].lower() != 'bearer'
                    or type(expires) is not int or not 1 <= expires <= 3600
                    or not scopes or len(scopes) != len(set(scopes)) or not set(scopes) <= set(requested_scopes)):
                raise ValueError()
            return {'access_token': access, 'refresh_token': refresh, 'token_type': 'Bearer',
                    'scope': ' '.join(scopes), 'expires_at': int(time.time()) + expires}
        except (TypeError, ValueError, KeyError, AttributeError):
            raise ProviderError('服务令牌类型、有效期或权限范围不符合连接要求。') from None

    @sensitive_variables()
    def exchange(self, *, response_url, state, verifier, nonce, scopes):
        try:
            url = urlsplit(response_url)
            expected = urlsplit(self.callback_uri)
            pairs = parse_qsl(url.query, keep_blank_values=True, strict_parsing=True)
            values = dict(pairs)
            if (url.scheme != expected.scheme or url.netloc != expected.netloc or url.path != expected.path
                    or url.fragment or expected.query or len(pairs) != len(values)
                    or not set(values) <= {'code', 'state', 'iss', 'error', 'error_description', 'error_uri'}
                    or len(values.get('state', '')) > 200 or not hmac.compare_digest(values.get('state', ''), state)
                    or not 1 <= len(values.get('code', '')) <= 2048 or values.get('error')
                    or ('iss' in values and values['iss'] != self.issuer)):
                raise ValueError()
        except (ValueError, TypeError):
            raise ProviderError('授权回调地址、状态或一次性代码无效。') from None
        try:
            self.metadata()
            with self.session(scope=scopes, state=state) as session:
                token = session.fetch_token(self.endpoint.origin + '/oauth/token/',
                    authorization_response=response_url, code_verifier=verifier, resource=self.resource,
                    allow_redirects=False, timeout=10)
            tokens = self.tokens(token, scopes)
            return {'subject': self.identity(token, nonce), 'tokens': tokens}
        except Exception:
            # Library/provider exceptions may carry entire HTTP responses or
            # token fields. Keep them out of web/log error responses.
            raise ProviderError('授权交换或服务身份验证失败；请重新发起授权。') from None

    @sensitive_variables()
    def refresh(self, tokens):
        try:
            with self.session(scope=tokens['scope'].split()) as session:
                fresh = session.refresh_token(self.endpoint.origin + '/oauth/token/',
                    refresh_token=tokens['refresh_token'], resource=self.resource,
                    allow_redirects=False, timeout=10)
            result = self.tokens(fresh, tokens['scope'].split())
            if result['refresh_token'] == tokens['refresh_token']:
                raise ValueError()
            # Refresh does not establish another person. A returned ID token
            # requires the original nonce and subject validation by the flow.
            return {'tokens': result, 'id_token': fresh.get('id_token')}
        except Exception:
            raise ProviderError('令牌刷新结果无法确认；需要重新授权，不能重放旧刷新凭据。') from None

    @sensitive_variables()
    def revoke(self, tokens):
        try:
            with self.session() as session:
                for name in ('refresh_token', 'access_token'):
                    response = session.revoke_token(self.endpoint.origin + '/oauth/revoke_token/',
                        token=tokens[name], token_type_hint=name, allow_redirects=False, timeout=10)
                    if response.status_code != 200:
                        raise ValueError()
        except Exception:
            raise ProviderError('远程撤销尚未确认。') from None

    def instance(self, tokens):
        return self.read('/api/v1/identity/', tokens)

    def workspaces(self, tokens):
        return self.read('/api/v1/workspaces/', tokens)

    def read(self, path, tokens):
        response = self.transport.request('GET', path, headers={'Authorization': 'Bearer ' + tokens['access_token']})
        if response.status != 200:
            raise ProviderError('服务拒绝了所需的授权查询。')
        return response.json()
