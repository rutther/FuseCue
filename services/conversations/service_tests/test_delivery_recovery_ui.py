"""HTTP checks selected explicitly; core recovery behavior has its own suite."""
from django.conf import settings
from django.test import Client
from siteos_conversations import api
from siteos_conversations.models import Event
from service_tests import test_delivery_recovery as fixtures


class DeliveryRecoveryHTTPTests(fixtures.DeliveryRecoveryTests):
    def test_http_csrf_confirmation_and_lost_response_replay(self):
        thread,message,attempt,payload,sender=self.ambiguous();row=self.receipt(attempt)
        client=Client(enforce_csrf_checks=True);client.force_login(self.user)
        url=self.root+'runtime/delivery/'+str(row.pk)+'/'
        data={'digest':row.digest,'expected_revision':thread.revision,'idempotency_key':'http-review','confirmed':'on'}
        self.assertEqual(client.post(url,data).status_code,403)
        page=client.get(url);self.assertEqual(page.status_code,200)
        self.assertContains(page,'已送达');self.assertNotContains(page,attempt.claim_token.hex)
        self.assertContains(page,'原发送情况')
        csrf=client.cookies[settings.CSRF_COOKIE_NAME].value
        no_confirm={k:v for k,v in data.items() if k!='confirmed'}
        self.assertEqual(client.post(url,no_confirm,HTTP_X_CSRFTOKEN=csrf).status_code,400)
        for _ in range(2):self.assertEqual(client.post(url,data,HTTP_X_CSRFTOKEN=csrf).status_code,302)
        self.assertEqual(Event.objects.filter(event_type='message.delivery_reconciled').count(),1)
        self.assertContains(client.get(url),'这份收据已处理')
        self.assertEqual(sender.call_count,1)

    def test_http_stale_review_keeps_original_pending_and_no_resend(self):
        thread,message,attempt,payload,sender=self.ambiguous();row=self.receipt(attempt)
        url=self.root+'runtime/delivery/'+str(row.pk)+'/'
        api.add_note(self.context,thread.pk,body='Synthetic concurrent note',expected_revision=thread.revision,idempotency_key='concurrent-note')
        result=self.client.post(url,{'digest':row.digest,'expected_revision':thread.revision,'idempotency_key':'stale-http','confirmed':'on'})
        self.assertEqual(result.status_code,409);self.assertContains(result,'刷新证据后重试',status_code=409)
        row.refresh_from_db();self.assertEqual(row.state,'attention');self.assertEqual(sender.call_count,1)

    def test_http_current_viewer_cannot_read_recovery_evidence(self):
        thread,message,attempt,payload,sender=self.ambiguous();row=self.receipt(attempt)
        self.member.role='viewer';self.member.save(update_fields=['role'])
        url=self.root+'runtime/delivery/'+str(row.pk)+'/'
        self.assertEqual(self.client.get(url).status_code,403)

    def test_runtime_entry_and_empty_recovery_are_real_routes(self):
        runtime=self.client.get(self.root+'runtime/');self.assertContains(runtime,'投递核对')
        page=self.client.get(self.root+'runtime/delivery/')
        self.assertEqual(page.status_code,200)
        self.assertContains(page,'没有待核对的平台状态收据')
        self.assertContains(page,'没有结果未知的发送')
