"""Permanent real-ORM recovery-window tests, without provider or credential I/O."""

from datetime import timedelta
import uuid

from django.db import connection
from django.test import TestCase
from django.utils import timezone

from console import test_public_lead_capture as capture_fixtures
from leads.marketing_delivery import _payload_hash, recover_legacy_meta_handoffs
from leads.models import LeadEventAttempt, LeadEventOutbox, LeadEventResult, LeadFormDefinition, LeadSubmission
from marketing.models import MarketingIntegration, MarketingProvider
from sitecore.models import Site


class MarketingSchedulerRecoveryTests(TestCase):
    @classmethod
    def setUpClass(cls):
        existing = set(connection.introspection.table_names())
        cls.created_models = []
        with connection.schema_editor() as editor:
            for model in capture_fixtures.PublicLeadCaptureVerticalTests.unmanaged_models:
                if model._meta.db_table not in existing:
                    editor.create_model(model)
                    cls.created_models.append(model)
                    existing.add(model._meta.db_table)
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        try:
            super().tearDownClass()
        finally:
            with connection.schema_editor() as editor:
                for model in reversed(cls.created_models):
                    editor.delete_model(model)

    def setUp(self):
        self.now = timezone.now().replace(microsecond=0)
        self.site = Site.objects.create(code='scheduler_recovery', name='Synthetic scheduler', default_locale='en')
        self.form = LeadFormDefinition.objects.create(site=self.site, code='recovery', name='Synthetic only',
                                                      capi_enabled=False, notify_emails='')
        self.lead = LeadSubmission.objects.create(site=self.site, form=self.form,
            full_name='Synthetic scheduler', submitted_at=self.now, stage_updated_at=self.now)
        provider, _ = MarketingProvider.objects.get_or_create(code='google', defaults={'name': 'Google'})
        self.integration = MarketingIntegration.objects.create(site=self.site, provider=provider,
            integration_type='data_manager', name='Synthetic original account', enabled=False,
            public_id=str(1000000000000 + uuid.uuid4().int % 1000000000000))

    def events(self, count, *, status, attempts=1):
        # Full SQL has one stage/name per lead/integration; use independent
        # synthetic leads instead of bypassing that real uniqueness contract.
        leads = LeadSubmission.objects.bulk_create([LeadSubmission(site=self.site, form=self.form,
            full_name='Synthetic window record', submitted_at=self.now, stage_updated_at=self.now)
            for _ in range(count)])
        rows = [LeadEventOutbox(submission=lead, integration=self.integration, stage_key='qualified',
            event_name='qualified_lead', event_id='synthetic-' + uuid.uuid4().hex, payload_json={'fixture': True},
            status=status, attempts=attempts, provider_request_id=f'current-{uuid.uuid4().hex}')
            for lead in leads]
        return LeadEventOutbox.objects.bulk_create(rows)

    def accepted(self, events, *, generation=2, final='sent'):
        attempts = LeadEventAttempt.objects.bulk_create([
            LeadEventAttempt(outbox=event, generation=generation, attempt_number=event.attempts,
                state='accepted', result_status='processing', lead_version=event.submission.updated_at,
                integration_version=self.integration.updated_at, event_id=event.event_id,
                public_id=self.integration.public_id, payload_hash=_payload_hash(event), delivery_mode='live',
                provider_request_id=event.provider_request_id, handoff_at=self.now-timedelta(minutes=4),
                accepted_at=self.now-timedelta(minutes=3), finished_at=self.now-timedelta(minutes=3))
            for event in events])
        LeadEventResult.objects.bulk_create([
            LeadEventResult(outbox=event, attempt=attempt, generation=generation,
                attempt_number=event.attempts, provider_request_id=event.provider_request_id,
                status=final, response_json={'synthetic-final': final}, completed_at=self.now-timedelta(minutes=2))
            for event, attempt in zip(events, attempts)])
        return attempts

    def test_aligned_google_terminal_fact_does_not_rewrite_summary(self):
        # A final receipt supersedes the accepted upload's processing status.
        # Comparing only result_status would rewrite timestamps on every tick.
        for status in ('sent', 'partial', 'failed'):
            with self.subTest(status=status):
                event = self.events(1, status=status)[0]
                self.accepted([event], final=status)
                stamp = self.now-timedelta(minutes=1)
                LeadEventOutbox.objects.filter(pk=event.pk).update(updated_at=stamp,
                    last_attempt_at=stamp, response_json={'synthetic-final': status})
                recover_legacy_meta_handoffs(self.now)
                event.refresh_from_db()
                self.assertEqual((event.status, event.updated_at, event.last_attempt_at), (status, stamp, stamp))

    def test_aligned_google_uploads_do_not_starve_a_missing_unknown_projection(self):
        # 1000 consistent generation2 uploads sort before the missing generation1
        # projection; they must not consume the finite recovery work window.
        noise = self.events(1000, status='sent')
        self.accepted(noise)
        target = self.events(1, status='sending')[0]
        LeadEventAttempt.objects.create(outbox=target, generation=1, attempt_number=1,
            state='unknown', result_status='unknown', lead_version=target.submission.updated_at,
            integration_version=self.integration.updated_at, event_id=target.event_id,
            public_id=self.integration.public_id, payload_hash=_payload_hash(target), delivery_mode='live',
            handoff_at=self.now-timedelta(minutes=20), finished_at=self.now-timedelta(minutes=15))
        recover_legacy_meta_handoffs(self.now)
        target.refresh_from_db()
        self.assertEqual(target.status, 'unknown')
        self.assertIsNone(target.next_attempt_at)
        self.assertEqual(target.attempts, 1)

    def test_old_requests_do_not_starve_current_legacy_terminal_result(self):
        noise = self.events(1000, status='processing', attempts=2)
        # These are real old terminal facts, not current request identities.
        LeadEventResult.objects.bulk_create([LeadEventResult(outbox=event, generation=0, attempt_number=1,
            provider_request_id='old-' + uuid.uuid4().hex, status='sent',
            response_json={'synthetic-old': True}, completed_at=self.now) for event in noise])
        target = self.events(1, status='processing')[0]
        LeadEventResult.objects.create(outbox=target, generation=0, attempt_number=1,
            provider_request_id=target.provider_request_id, status='partial',
            response_json={'synthetic-current': True}, completed_at=self.now-timedelta(days=1))
        recover_legacy_meta_handoffs(self.now)
        target.refresh_from_db()
        self.assertEqual(target.status, 'partial')
        self.assertEqual(target.response_json, {'synthetic-current': True})
        self.assertIsNone(target.next_attempt_at)
        self.assertEqual(set(LeadEventOutbox.objects.filter(pk__in=[e.pk for e in noise])
                             .values_list('status', flat=True)), {'processing'})
