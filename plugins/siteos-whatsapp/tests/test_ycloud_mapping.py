import hashlib, hmac, json, time
from types import SimpleNamespace
from unittest import TestCase as SimpleTestCase
from siteos_whatsapp.ycloud import verify_ycloud_signature, ycloud_event_matches_account, ycloud_webhook_events

class YCloudSignatureTests(SimpleTestCase):
    secret = 'whsec-unit-test'
    body = b'{"id":"evt-1"}'

    def signature(self, timestamp: int) -> str:
        digest = hmac.new(
            self.secret.encode('utf-8'),
            str(timestamp).encode('ascii') + b'.' + self.body,
            hashlib.sha256,
        ).hexdigest()
        return f't={timestamp},s={digest}'

    def test_valid_signature_uses_raw_body_and_constant_contract(self):
        self.assertTrue(
            verify_ycloud_signature(
                self.body,
                self.signature(1_788_200_000),
                self.secret,
                now=1_788_200_100,
            )
        )
        self.assertFalse(
            verify_ycloud_signature(
                self.body + b' ',
                self.signature(1_788_200_000),
                self.secret,
                now=1_788_200_100,
            )
        )

    def test_stale_future_wrong_and_malformed_signatures_fail_closed(self):
        timestamp = 1_788_200_000
        for header, now in (
            (self.signature(timestamp), timestamp + 301),
            (self.signature(timestamp), timestamp - 301),
            (f't={timestamp},s={"0" * 64}', timestamp),
            ('missing-fields', timestamp),
        ):
            with self.subTest(header=header, now=now):
                self.assertFalse(
                    verify_ycloud_signature(self.body, header, self.secret, now=now)
                )

class YCloudEventMappingTests(SimpleTestCase):
    def setUp(self):
        self.account = SimpleNamespace(
            external_id='100000000001',
            configuration={
                'transport_provider': 'ycloud',
                'waba_id': '200000000001',
                'business_phone_e164': '+12025550101',
            },
        )

    def test_inbound_text_and_provider_id_are_normalized(self):
        payload = {
            'id': 'evt-inbound-1',
            'type': 'whatsapp.inbound_message.received',
            'apiVersion': 'v2',
            'whatsappInboundMessage': {
                'id': 'ycloud-message-1',
                'wamid': 'wamid.inbound-1',
                'wabaId': '200000000001',
                'from': '+12025550102',
                'to': '+12025550101',
                'sendTime': '2026-09-01T10:00:00.000Z',
                'customerProfile': {'name': 'Omar'},
                'type': 'text',
                'text': {'body': 'Need project information'},
                'referral': {
                    'ctwa_clid': 'ctwa-test-1',
                    'source_id': 'ad-1',
                    'source_url': 'https://fb.me/ctwa-ad-1',
                    'headline': 'Chat with Example team',
                },
            },
        }

        events = ycloud_webhook_events(payload, account=self.account)

        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event['event_type'], 'message')
        self.assertEqual(event['phone_number_id'], '100000000001')
        self.assertEqual(event['wa_id'], '12025550102')
        self.assertEqual(event['message_id'], 'wamid.inbound-1')
        self.assertEqual(event['message']['ycloud_message_id'], 'ycloud-message-1')
        self.assertEqual(event['message']['referral']['ctwa_clid'], 'ctwa-test-1')
        self.assertEqual(event['message']['referral']['source_url'], 'https://fb.me/ctwa-ad-1')
        self.assertEqual(event['message']['referral']['headline'], 'Chat with Example team')
        self.assertEqual(event['contact']['profile']['name'], 'Omar')

    def test_contact_unsubscribe_is_normalized_as_durable_preference_event(self):
        payload = {
            'id': 'evt-unsubscribe-1',
            'type': 'contact.unsubscribe.created',
            'apiVersion': 'v2',
            'createTime': '2026-09-01T10:00:00.000Z',
            'unsubscriberChanged': {
                'id': 'unsubscribe-1',
                'phoneNumber': '+12025550102',
                'source': 'API',
                'updateTime': '2026-09-01T10:00:00.000Z',
            },
        }

        events = ycloud_webhook_events(payload, account=self.account)

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['event_type'], 'contact_preference')
        self.assertEqual(events[0]['wa_id'], '12025550102')
        self.assertEqual(events[0]['preference'], 'stop')
        self.assertEqual(events[0]['preference_timestamp'],'2026-09-01T10:00:00.000Z')
        self.assertEqual(events[0]['preference_timestamp_unit'],'rfc3339')
        self.assertEqual(len(events[0]['event_fingerprint']), 64)

    def test_inbound_username_only_contact_uses_business_scoped_user_id(self):
        payload = {
            'id': 'evt-bsuid-1',
            'type': 'whatsapp.inbound_message.received',
            'whatsappInboundMessage': {
                'id': 'ycloud-bsuid-1',
                'wamid': 'wamid.bsuid-1',
                'wabaId': '200000000001',
                'fromUserId': 'US.13491208655302741918',
                'to': '+12025550101',
                'type': 'text',
                'text': {'body': 'Username-only message'},
            },
        }

        event = ycloud_webhook_events(payload, account=self.account)[0]

        self.assertEqual(event['wa_id'], 'US.13491208655302741918')

    def test_group_inbound_and_status_are_retained_separately_from_individual_messages(self):
        raw={'id':'wamid.group-in','wabaId':'200000000001','from':'+12025550102',
            'to':'+12025550101','groupId':'123456789@g.us','type':'text','text':{'body':'Group only'}}
        payload={'id':'evt-group-in','type':'whatsapp.inbound_message.received','whatsappInboundMessage':raw}
        event=ycloud_webhook_events(payload,account=self.account)[0]
        self.assertEqual(event['event_type'],'group_message')
        self.assertEqual(event['value']['group_id'],'123456789@g.us')
        self.assertTrue(ycloud_event_matches_account(payload,account=self.account))
        status={'id':'evt-group-status','type':'whatsapp.message.updated','whatsappGroup':{
            'wabaId':'200000000001','phoneNumberId':self.account.external_id,
            'displayPhoneNumber':'12025550101','groupId':'123456789@g.us',
            'type':'message_status','status':'delivered','statuses':[{'id':'wamid.group-out','status':'delivered'}]}}
        self.assertEqual(ycloud_webhook_events(status,account=self.account)[0]['event_type'],'group_message')
        self.assertTrue(ycloud_event_matches_account(status,account=self.account))
        status['whatsappGroup']['phoneNumberId']='wrong-business-id'
        self.assertFalse(ycloud_event_matches_account(status,account=self.account))

    def test_business_app_echo_preserves_wamid_for_reply_context(self):
        payload = {
            'id': 'evt-echo-1',
            'type': 'whatsapp.smb.message.echoes',
            'whatsappMessage': {
                'id': 'ycloud-echo-1',
                'wamid': 'wamid.echo-1',
                'wabaId': '200000000001',
                'from': '+12025550101',
                'to': '+12025550102',
                'sendTime': '2026-09-01T10:01:00.000Z',
                'type': 'text',
                'text': {'body': 'Reply from Business App'},
            },
        }

        event = ycloud_webhook_events(payload, account=self.account)[0]

        self.assertEqual(event['event_type'], 'message_echo')
        self.assertEqual(event['message_id'], 'wamid.echo-1')
        self.assertEqual(event['wa_id'], '12025550102')

    def test_platform_user_preferences_use_business_scope_and_preserve_hidden_identity(self):
        payload = {'id': 'evt-platform-stop', 'type': 'whatsapp.user.preferences',
            'whatsappUserPreference': {'wabaId': '200000000001', 'businessPhoneNumber': '+12025550101',
                'businessPhoneId': self.account.external_id, 'userId': 'US.preference-hidden',
                'category': 'marketing_messages', 'value': 'stop', 'timestamp': 1762325346000}}
        events = ycloud_webhook_events(payload, account=self.account)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['event_type'], 'contact_preference')
        self.assertEqual(events[0]['wa_id'], 'US.preference-hidden')
        self.assertEqual(events[0]['preference'], 'stop')
        self.assertEqual(events[0]['preference_timestamp'],1762325346000)
        self.assertEqual(events[0]['preference_timestamp_unit'],'milliseconds')
        self.assertTrue(ycloud_event_matches_account(payload, account=self.account))
        payload['whatsappUserPreference']['businessPhoneId'] = 'another-business-phone'
        self.assertFalse(ycloud_event_matches_account(payload, account=self.account))
        payload['whatsappUserPreference']['businessPhoneId'] = self.account.external_id
        payload['whatsappUserPreference']['value'] = 'unknown'
        self.assertEqual(ycloud_webhook_events(payload, account=self.account), [])

    def test_status_uses_ycloud_id_for_accepted_message_lookup_and_keeps_wamid(self):
        payload = {
            'id': 'evt-status-1',
            'type': 'whatsapp.message.updated',
            'whatsappMessage': {
                'id': 'ycloud-message-1',
                'wamid': 'wamid.outbound-1',
                'status': 'delivered',
                'deliverTime': '2026-09-01T10:02:00.000Z',
                'externalId': 'crm-idempotency-key',
                'pricingCategory': 'utility',
            },
        }

        event = ycloud_webhook_events(payload, account=self.account)[0]

        self.assertEqual(event['event_type'], 'status')
        self.assertEqual(event['message_id'], 'ycloud-message-1')
        self.assertEqual(event['delivery_status'], 'delivered')
        self.assertEqual(event['status']['wamid'], 'wamid.outbound-1')
        self.assertEqual(len(event['event_fingerprint']), 64)

    def test_history_and_contact_sync_become_privacy_governed_audit_events(self):
        history_payload = {
            'id': 'evt-history-1',
            'type': 'whatsapp.smb.history',
            'whatsappInboundMessage': {
                'id': 'ycloud-history-1',
                'wamid': 'wamid.history-1',
                'wabaId': '200000000001',
                'from': '+12025550102',
                'to': '+12025550101',
                'type': 'text',
                'text': {'body': 'Existing customer history'},
            },
        }
        contact_payload = {
            'id': 'evt-contact-sync-1',
            'type': 'whatsapp.smb.app.state.sync',
            'whatsappSmbAppStateSync': {
                'wabaId': '200000000001',
                'phoneNumber': '+12025550101',
                'stateSync': [{'action': 'add', 'contact': {'phoneNumber': '+12025550102'}}],
            },
        }

        history = ycloud_webhook_events(history_payload, account=self.account)[0]
        contact = ycloud_webhook_events(contact_payload, account=self.account)[0]

        self.assertEqual(history['event_type'], 'history')
        self.assertEqual(history['value']['direction'], 'inbound')
        self.assertEqual(history['provider_event_id'], 'evt-history-1')
        self.assertEqual(len(history['event_fingerprint']), 64)
        self.assertEqual(contact['event_type'], 'contact_sync')
        self.assertEqual(contact['provider_event_id'], 'evt-contact-sync-1')
        self.assertEqual(len(contact['event_fingerprint']), 64)
        self.assertTrue(ycloud_event_matches_account(history_payload, account=self.account))
        self.assertTrue(ycloud_event_matches_account(contact_payload, account=self.account))

        contact_payload['whatsappSmbAppStateSync']['phoneNumber'] = '+15550000000'
        self.assertFalse(ycloud_event_matches_account(contact_payload, account=self.account))

    def test_wrong_waba_or_business_number_cannot_match_account(self):
        wrong_waba = {
            'type': 'whatsapp.inbound_message.received',
            'whatsappInboundMessage': {
                'wabaId': 'wrong-waba',
                'to': '+12025550101',
            },
        }
        wrong_phone = {
            'type': 'whatsapp.inbound_message.received',
            'whatsappInboundMessage': {
                'wabaId': '200000000001',
                'to': '+15550000000',
            },
        }
        self.assertFalse(ycloud_event_matches_account(wrong_waba, account=self.account))
        self.assertFalse(ycloud_event_matches_account(wrong_phone, account=self.account))
