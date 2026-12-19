"""Bounded, socket-free Google OAuth framing regressions for our credential loader."""

import http.client
from io import BytesIO
import json
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase
from google.auth.exceptions import TransportError
from google.auth.transport.requests import Request
import requests
from requests.adapters import BaseAdapter
from urllib3 import HTTPResponse

from leads.google_data_manager import _load_google_credentials


class _FramedSocket:
    def __init__(self, chunk_line):
        body = b'{"access_token":"synthetic-access-token","expires_in":3600,"token_type":"Bearer"}'
        self.stream = BytesIO(
            b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n'
            + chunk_line(len(body)) + b'\r\n' + body + b'\r\n0\r\n\r\n'
        )

    def makefile(self, *args, **kwargs):
        return self.stream


class _OAuthFramingAdapter(BaseAdapter):
    """Only the wire response is synthetic; parsing/authentication remain real."""

    def __init__(self, chunk_line):
        super().__init__()
        self.chunk_line = chunk_line

    def send(self, request, **kwargs):
        if request.url != 'https://oauth2.googleapis.com/token':
            raise AssertionError('Unexpected credential destination')
        raw = http.client.HTTPResponse(_FramedSocket(self.chunk_line), method='POST')
        raw.begin()
        response = requests.Response()
        response.status_code = 200
        response.url = request.url
        response.request = request
        response.raw = HTTPResponse(
            body=raw, original_response=raw, headers=dict(raw.getheaders()),
            status=200, preload_content=False,
        )
        return response

    def close(self):
        pass


class GoogleOAuthTransportBoundaryTests(SimpleTestCase):
    def _load(self, chunk_line):
        info = json.dumps({
            'type': 'authorized_user', 'client_id': 'synthetic-client',
            'client_secret': 'synthetic-secret', 'refresh_token': 'synthetic-refresh',
        })
        integration = SimpleNamespace(
            config_json={'credentials_mode': 'authorized_user'},
            secret_ref='HK_REMEDIATION_SYNTHETIC_OAUTH',
        )
        with requests.Session() as session:
            session.trust_env = False
            session.mount('https://', _OAuthFramingAdapter(chunk_line))
            transport = Request(session=session)
            with (
                patch.dict('os.environ', {'HK_REMEDIATION_SYNTHETIC_OAUTH': info}),
                patch('google.auth.transport.requests.Request', return_value=transport),
            ):
                return _load_google_credentials(integration)

    def test_loader_accepts_valid_bounded_chunked_oauth_response(self):
        self.assertEqual(self._load(lambda size: format(size, 'x').encode()), 'synthetic-access-token')

    def test_loader_rejects_oversized_chunk_line_before_issuing_credential(self):
        # 70 KB, one bounded response; no loopback/network or unbounded allocation.
        with self.assertRaises(TransportError):
            self._load(lambda size: b'0' * 70000 + format(size, 'x').encode())
