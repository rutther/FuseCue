import hashlib
import hmac
import json
from unittest import TestCase

from siteos_whatsapp.webhooks import parse_meta_body
from siteos_whatsapp.types import InboundEventError


class MetaWebhookTests(TestCase):
    secret = 'synthetic-signature-key'

    def signed(self, payload):
        raw = json.dumps(payload).encode()
        return raw, 'sha256=' + hmac.new(self.secret.encode(), raw, hashlib.sha256).hexdigest()

    def test_verified_text_event_keeps_account_message_and_referral_identity(self):
        payload = {'object':'whatsapp_business_account','entry':[{'id':'200000000001','changes':[{'field':'messages',
            'value':{'metadata':{'phone_number_id':'100000000001'},'contacts':[{'wa_id':'12025550102','profile':{'name':'Synthetic'}}],
                     'messages':[{'id':'wamid.synthetic','from':'12025550102','type':'text','text':{'body':'Hello'},
                                  'referral':{'ctwa_clid':'synthetic-click'}}]}}]}]}
        raw, signature = self.signed(payload)
        events = parse_meta_body(raw, signature, self.secret)
        self.assertEqual(len(events), 1)
        self.assertEqual((events[0]['phone_number_id'],events[0]['message_id']),('100000000001','wamid.synthetic'))
        self.assertEqual(events[0]['message']['referral']['ctwa_clid'], 'synthetic-click')

    def test_invalid_signature_or_scalar_event_arrays_cannot_be_acknowledged_as_empty(self):
        raw, signature = self.signed({'object':'whatsapp_business_account','entry':'invalid-array'})
        with self.assertRaises(InboundEventError):
            parse_meta_body(raw, 'sha256=bad', self.secret)
        with self.assertRaises(InboundEventError):
            parse_meta_body(raw, signature, self.secret)

    def test_duplicate_json_keys_are_rejected_after_signature_verification(self):
        raw = b'{"object":"other","object":"whatsapp_business_account"}'
        signature = 'sha256=' + hmac.new(self.secret.encode(),raw,hashlib.sha256).hexdigest()
        with self.assertRaises(InboundEventError):
            parse_meta_body(raw, signature, self.secret)
