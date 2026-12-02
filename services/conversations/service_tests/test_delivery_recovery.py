"""Controlled reconciliation uses authenticated provider evidence, never a send."""
from types import SimpleNamespace
from unittest.mock import Mock,patch
import uuid
from django.core.exceptions import PermissionDenied,ValidationError
from django.test import TransactionTestCase
from django.utils import timezone
from service_tests import test_channel_webhooks as fixtures
from service_tests.test_workspace import WorkspaceFixture
from identity.models import ChannelWebhookReceipt
from siteos_conversations import api,outbound,configuration
from siteos_conversations.models import Conversation,DeliveryAttempt,Message,Event

class DeliveryRecoveryTests(WorkspaceFixture,TransactionTestCase):
    envelope=fixtures.WebhookTests.envelope
    post=fixtures.WebhookTests.post

    def setUp(self):
        super().setUp()
        from service.channel_accounts import create_whatsapp,set_switches
        self.wa=create_whatsapp(self.context,inbox_id=self.inbox.pk,name='Recovery synthetic',provider='meta',
            provider_scope='123456789',api_version='v24.0',display_identity='Synthetic',
            values={'token':'synthetic','app_secret':'synthetic-app','verify_token':'synthetic-verify'},idempotency_key='recovery-account')
        self.wa=set_switches(self.context,account_id=self.wa.pk,receive=True,send=True,
            expected_revision=self.wa.revision,idempotency_key='recovery-enable')
        self.url=f'/webhooks/whatsapp/{self.wa.account_key}/{self.wa.active_binding_id}/'
    def ambiguous(self):
        from service.channel_webhooks import process_pending
        from siteos_conversations.delivery import deliver_one
        self.post(self.envelope());process_pending()
        thread=Conversation.objects.get(account=self.wa)
        message=outbound.queue_text(self.context,thread.pk,body='Synthetic recovery',
            expected_revision=thread.revision,idempotency_key='recovery-message')
        attempt=DeliveryAttempt.objects.get(message=message)
        payloads=[]
        def timeout(binding,payload,key):
            payloads.append(dict(payload));raise TimeoutError('never expose private response')
        sender=Mock(side_effect=timeout)
        self.assertEqual(deliver_one(self.workspace.pk,attempt.pk,sender),'unknown')
        attempt.refresh_from_db();thread.refresh_from_db()
        return thread,message,attempt,payloads[0],sender

    def receipt(self,attempt,*,status='delivered',recipient='15550000001',reference=None,external_id='wamid.recovery'):
        from service.channel_webhooks import process_pending
        tag=reference if reference is not None else 'cv1:'+str(attempt.message.message_key)+':'+str(attempt.epoch)+':'+attempt.claim_token.hex
        self.assertEqual(self.post(self.envelope(status={'id':external_id,'status':status,'recipient_id':recipient,
            'timestamp':str(int(timezone.now().timestamp())),'biz_opaque_callback_data':tag})).status_code,200)
        process_pending()
        return ChannelWebhookReceipt.objects.filter(kind='status').latest('created_at')

    def test_send_has_committed_attempt_reference_before_transport(self):
        thread,message,attempt,payload,sender=self.ambiguous()
        self.assertEqual(payload['_siteos_delivery_reference'],
            'cv1:'+str(message.message_key)+':'+str(attempt.epoch)+':'+attempt.claim_token.hex)
        self.assertEqual(sender.call_count,1)

    def test_signed_unknown_requires_explicit_review_then_atomic_idempotent_reconcile(self):
        from service.delivery_recovery import review,reconcile
        thread,message,attempt,payload,sender=self.ambiguous();row=self.receipt(attempt)
        self.assertEqual(row.state,'attention');attempt.refresh_from_db();self.assertEqual(attempt.status,'unknown')
        info=review(self.context,row.pk)
        self.assertEqual(info['attempt_id'],attempt.pk);self.assertTrue(info['can_reconcile'])
        kwargs={'receipt_key':row.pk,'digest':row.digest,'expected_revision':thread.revision,'idempotency_key':'review-one'}
        for _ in range(2):reconcile(self.context,**kwargs)
        row.refresh_from_db();attempt.refresh_from_db();message.refresh_from_db()
        self.assertEqual((row.state,attempt.status,message.state),('processed','accepted','delivered'))
        self.assertEqual(attempt.external_message_id,'wamid.recovery')
        self.assertEqual(bytes(row.sealed),b'');self.assertEqual(sender.call_count,1)
        self.assertEqual(Event.objects.filter(event_type='message.delivery_reconciled').count(),1)

    def test_guessed_id_or_wrong_attempt_nonce_is_not_evidence(self):
        from service.delivery_recovery import review,reconcile
        thread,message,attempt,payload,sender=self.ambiguous();row=self.receipt(attempt,reference=str(message.message_key))
        self.assertFalse(review(self.context,row.pk)['can_reconcile'])
        with self.assertRaises(ValidationError):
            reconcile(self.context,receipt_key=row.pk,digest=row.digest,expected_revision=thread.revision,idempotency_key='bad-proof')
        attempt.refresh_from_db();row.refresh_from_db()
        self.assertEqual((attempt.status,row.state),('unknown','attention'));self.assertEqual(sender.call_count,1)

    def test_recipient_conflict_or_changed_binding_never_closes_original(self):
        from service.delivery_recovery import reconcile
        thread,message,attempt,payload,sender=self.ambiguous();row=self.receipt(attempt,recipient='15550009999')
        with self.assertRaises(ValidationError):
            reconcile(self.context,receipt_key=row.pk,digest=row.digest,expected_revision=thread.revision,idempotency_key='wrong-recipient')
        row=self.receipt(attempt,external_id='wamid.correct-recipient')
        from siteos_conversations.models import ChannelAccount
        ChannelAccount.objects.filter(pk=self.wa.pk).update(active_binding=None)
        with self.assertRaises(ValidationError):
            reconcile(self.context,receipt_key=row.pk,digest=row.digest,expected_revision=thread.revision,idempotency_key='changed-binding')
        attempt.refresh_from_db();self.assertEqual(attempt.status,'unknown');self.assertEqual(sender.call_count,1)

    def test_current_membership_and_revision_are_rechecked(self):
        from service.delivery_recovery import reconcile
        thread,message,attempt,payload,sender=self.ambiguous();row=self.receipt(attempt)
        with self.assertRaises(api.CommandConflict):
            reconcile(self.context,receipt_key=row.pk,digest=row.digest,expected_revision=thread.revision-1,idempotency_key='stale-review')
        self.member.enabled=False;self.member.save(update_fields=['enabled'])
        with self.assertRaises(PermissionDenied):
            reconcile(self.context,receipt_key=row.pk,digest=row.digest,expected_revision=thread.revision,idempotency_key='revoked-member')
        row.refresh_from_db();self.assertEqual(row.state,'attention')

    def test_failed_platform_status_is_not_delivered_and_no_automatic_resend(self):
        from service.delivery_recovery import reconcile
        from service.channel_runtime import drain_once
        thread,message,attempt,payload,sender=self.ambiguous();row=self.receipt(attempt,status='failed')
        reconcile(self.context,receipt_key=row.pk,digest=row.digest,expected_revision=thread.revision,idempotency_key='confirm-failed')
        attempt.refresh_from_db();message.refresh_from_db()
        self.assertEqual((attempt.status,message.state),('accepted','failed'))
        with patch('service.channel_runtime.send',side_effect=AssertionError('Reconciliation must not send')):drain_once()

    def test_service_adapter_maps_reference_without_leaking_internal_payload(self):
        from service.channel_runtime import send
        binding=self.wa.active_binding;client=Mock()
        payload={'to':'15550000001','type':'text','text':{'body':'Synthetic'},'_siteos_delivery_reference':'cv1:synthetic'}
        with patch('service.channel_runtime.client_for',return_value=client):send(binding,payload,'original-key')
        sent=client.send_message.call_args.kwargs
        self.assertNotIn('_siteos_delivery_reference',sent['payload'])
        self.assertEqual(sent['payload']['biz_opaque_callback_data'],'cv1:synthetic')
        self.assertEqual(sent['idempotency_key'],'original-key')
        binding.connection.provider='ycloud';client.reset_mock()
        with patch('service.channel_runtime.client_for',return_value=client):send(binding,payload,'original-key')
        sent=client.send_message.call_args.kwargs
        self.assertNotIn('_siteos_delivery_reference',sent['payload'])
        self.assertNotIn('biz_opaque_callback_data',sent['payload'])
        self.assertEqual(sent['idempotency_key'],'cv1:synthetic')

    def test_successful_replay_still_checks_current_privacy(self):
        from service.delivery_recovery import reconcile
        thread,message,attempt,payload,sender=self.ambiguous();row=self.receipt(attempt)
        values=dict(receipt_key=row.pk,digest=row.digest,expected_revision=thread.revision,idempotency_key='privacy-replay')
        reconcile(self.context,**values)
        Conversation.objects.filter(pk=thread.pk).update(privacy_state='restricted')
        with self.assertRaises(PermissionDenied):reconcile(self.context,**values)

    def test_legacy_ycloud_external_id_is_evidence_only_with_original_binding_and_claim(self):
        from service.delivery_recovery import _attempt
        thread,message,attempt,payload,sender=self.ambiguous()
        # Transport contract already emitted this immutable message key before
        # this change. A signed YCloud receipt carries external_id separately.
        link=attempt.binding.connection;link.provider='ycloud';link.save(update_fields=['provider'])
        attempt.binding.connection=link
        event={'message_id':'ycloud-result','delivery_status':'sent',
            'status':{'recipient_id':'15550000001','external_id':str(message.message_key)}}
        self.assertEqual(_attempt(attempt.binding,event).pk,attempt.pk)
        event['status']['external_id']=str(uuid.uuid4())
        with self.assertRaises(ValidationError):_attempt(attempt.binding,event)

    def test_nonce_and_platform_id_cannot_point_to_different_attempts(self):
        from service.delivery_recovery import review
        thread,message,attempt,payload,sender=self.ambiguous()
        other=Message.objects.create(conversation=thread,binding=attempt.binding,direction='outbound',state='sent',
            body='Other original',occurred_at=timezone.now())
        DeliveryAttempt.objects.create(message=other,binding=attempt.binding,status='accepted',external_message_id='wamid.conflicting')
        row=self.receipt(attempt,external_id='wamid.conflicting')
        self.assertFalse(review(self.context,row.pk)['can_reconcile'])
        attempt.refresh_from_db();self.assertEqual(attempt.status,'unknown')
