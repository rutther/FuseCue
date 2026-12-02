from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
import urllib.error

from siteos_whatsapp.graph import GraphWhatsAppCloudClient
from siteos_whatsapp.ycloud import YCloudWhatsAppClient
from siteos_whatsapp.types import WhatsAppCloudError, WhatsAppPolicyError
from siteos_whatsapp.http import JsonTransport


class Response:
    def __init__(self, body, headers=None):
        self.body = body
        self.headers = headers or {}
    def read(self, count):
        return self.body[:count]
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False


class Opener:
    def __init__(self, response=None, error=None):
        self.response, self.error = response, error
        self.calls = []
    def open(self, request, timeout):
        self.calls.append((request, timeout))
        if self.error:
            raise self.error
        return self.response


class TransportTests(TestCase):
    def test_template_read_is_get_fixed_provider_and_exact_language(self):
        from siteos_whatsapp.template_catalog import fetch
        row = {'id': 'one', 'name': 'order_update', 'language': 'en_US', 'status': 'APPROVED',
               'category': 'UTILITY', 'components': [{'type': 'BODY', 'text': 'Hello'}]}
        graph_opener = Opener(Response(json.dumps({'data': [row]}).encode()))
        graph = GraphWhatsAppCloudClient(token='synthetic', phone_number_id='12345', api_version='v24.0', opener=graph_opener)
        self.assertEqual(fetch(graph, provider='meta', waba_id='99999', name='order_update', language='en_US'), row)
        request = graph_opener.calls[0][0]
        self.assertEqual(request.method, 'GET')
        self.assertIsNone(request.data)
        self.assertTrue(request.full_url.startswith('https://graph.facebook.com/v24.0/99999/message_templates?'))
        with self.assertRaises(WhatsAppPolicyError):
            fetch(graph, provider='meta', waba_id='99999', name='order_update', language='fr')
        ycloud_opener = Opener(Response(json.dumps({**row, 'wabaId': '99999'}).encode()))
        ycloud = YCloudWhatsAppClient(api_key='synthetic', business_phone_e164='+15550000001', opener=ycloud_opener)
        self.assertEqual(fetch(ycloud, provider='ycloud', waba_id='99999', name='order_update', language='en_US'), row)
        self.assertEqual(ycloud_opener.calls[0][0].full_url, 'https://api.ycloud.com/v2/whatsapp/templates/99999/order_update/en_US')
        with self.assertRaises(WhatsAppPolicyError):
            fetch(ycloud, provider='ycloud', waba_id='../../other', name='order_update', language='en_US')

    def test_graph_real_payload_and_provider_result_without_a_crm_import(self):
        opener = Opener(Response(b'{"messages":[{"id":"wamid.synthetic"}]}', {'x-fb-trace-id':'trace'}))
        client = GraphWhatsAppCloudClient(token='synthetic-token', phone_number_id='100000000001',
                                          api_version='v26.0', opener=opener)
        result = client.send_message(payload={'to':'12025550102','type':'text','text':{'body':'Hello'}}, idempotency_key='message-key')
        request, _ = opener.calls[0]
        self.assertEqual(request.full_url, 'https://graph.facebook.com/v26.0/100000000001/messages')
        self.assertEqual(json.loads(request.data)['text']['body'], 'Hello')
        self.assertEqual((result.external_message_id, result.request_id), ('wamid.synthetic','trace'))

    def test_ycloud_sender_idempotency_and_unsubscribe_filters_are_preserved(self):
        opener = Opener(Response(b'{"id":"ycloud.synthetic"}'))
        client = YCloudWhatsAppClient(api_key='synthetic-key', business_phone_e164='+12025550101', opener=opener)
        result = client.send_message(payload={'to':'12025550102','type':'text','text':{'body':'Hello'},
                                     'messaging_product':'whatsapp'}, idempotency_key='message-key')
        request, _ = opener.calls[0]
        outgoing = json.loads(request.data)
        self.assertEqual(request.full_url, 'https://api.ycloud.com/v2/whatsapp/messages')
        self.assertEqual((outgoing['from'], outgoing['to'], outgoing['externalId']), ('+12025550101','+12025550102','message-key'))
        self.assertTrue(outgoing['filterBlocked'] and outgoing['filterUnsubscribed'])
        self.assertNotIn('messaging_product', outgoing)
        self.assertEqual(result.external_message_id, 'ycloud.synthetic')

    def test_timeout_and_missing_message_id_remain_unknown_not_safe_to_retry(self):
        for opener in [Opener(error=TimeoutError()), Opener(Response(b'{}'))]:
            with self.subTest(opener=opener), self.assertRaises(WhatsAppCloudError) as result:
                GraphWhatsAppCloudClient(token='synthetic', phone_number_id='100000000001', api_version='v26.0', opener=opener).send_message(payload={}, idempotency_key='x')
            self.assertTrue(result.exception.ambiguous)
            self.assertFalse(result.exception.retryable)

    def test_throttle_is_retryable_without_exposing_a_secret_echo(self):
        error = urllib.error.HTTPError('https://graph.facebook.com/test',429,'error',{},
                      BytesIO(b'{"error":{"code":130429,"message":"synthetic-secret"}}'))
        opener = Opener(error=error)
        with self.assertRaises(WhatsAppCloudError) as result:
            GraphWhatsAppCloudClient(token='synthetic-secret', phone_number_id='100000000001', api_version='v26.0', opener=opener).send_message(payload={}, idempotency_key='x')
        self.assertTrue(result.exception.retryable)
        self.assertNotIn('synthetic-secret', str(result.exception))

    def test_oversized_or_invalid_success_cannot_be_treated_as_a_known_rejection(self):
        for body in [b'x'*100, b'not json', b'[]', b'\xff']:
            transport = JsonTransport(opener=Opener(Response(body)), max_response_bytes=64)
            with self.subTest(body=body), self.assertRaises(WhatsAppCloudError) as result:
                transport.request(url='https://graph.facebook.com/v26.0/1/messages', body=b'{}', content_type='application/json', headers={})
            self.assertTrue(result.exception.ambiguous)

    def test_invalid_destination_cannot_steal_authorization_headers(self):
        opener = Opener(Response(b'{}'))
        with self.assertRaises(WhatsAppPolicyError):
            JsonTransport(opener=opener).request(url='https://unrelated.invalid/collect', body=b'{}', content_type='application/json', headers={'Authorization':'Bearer synthetic'})
        self.assertEqual(opener.calls, [])
        with self.assertRaises(WhatsAppPolicyError):
            GraphWhatsAppCloudClient(token='synthetic', phone_number_id='../accounts', api_version='v26.0', opener=opener)

    def test_media_upload_preserves_private_filename_safety_and_result(self):
        opener = Opener(Response(b'{"id":"media.synthetic"}'))
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'document.txt'
            path.write_bytes(b'Synthetic file')
            result = GraphWhatsAppCloudClient(token='synthetic', phone_number_id='100000000001', api_version='v26.0', opener=opener).upload_media(path=path, mime_type='text/plain', filename='safe\r\n.txt')
        request, _ = opener.calls[0]
        self.assertEqual(result.external_media_id, 'media.synthetic')
        self.assertIn(b'Synthetic file', request.data)
        self.assertNotIn(b'filename="safe\r\n.txt"', request.data)
