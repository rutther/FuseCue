from __future__ import annotations

import json
from datetime import timedelta
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core import mail
from django.db import IntegrityError, connection
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from console.access import (
    GROUP_BY_ROLE,
    ROLE_MARKETING_OPS,
    ROLE_SALES,
    ROLE_SALES_MANAGER,
    ROLE_SYSTEM_ADMIN,
    assignable_assignee_queryset_for_lead,
)
from console.models import AuditLog
from console.task_versions import task_version_token
from leads.crm_services import cancel_task
from leads.lead_workflow_services import (
    ACTIVITY_SUBJECT_MAX_LENGTH,
    FOLLOW_UP_NOTES_MAX_LENGTH,
    QUALIFICATION_NOTES_MAX_LENGTH,
    TASK_TITLE_MAX_LENGTH,
)
from leads.models import (
    Activity,
    Company,
    CompanyContactPoint,
    CompanyPoolState,
    ConsentRecord,
    Contact,
    CustomerSource,
    LeadConversion,
    LeadEventOutbox,
    LeadEventAttempt,
    LeadEventResult,
    LeadInboundEvent,
    LeadNotificationAttempt,
    LeadFormDefinition,
    LeadSubmission,
    Opportunity,
    SalesTeam,
    SalesTeamMember,
    SavedView,
    Task,
)
from marketing.models import CanonicalEvent, MarketingIntegration, MarketingProvider
from sitecore.models import Cta, PageRoute, Site, SiteLocale


class _DocumentContractParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.h1_count = 0
        self.stylesheets: list[str] = []
        self.scripts: list[str] = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == 'h1':
            self.h1_count += 1
        elif tag == 'link' and values.get('rel') == 'stylesheet':
            self.stylesheets.append(values.get('href', ''))
        elif tag == 'script' and values.get('src'):
            self.scripts.append(values['src'])


class LeadViewsV2ContractTests(TestCase):
    """HTTP, authorization and rendered-shell contract for the v2 lead slice."""

    unmanaged_models = (
        Site,
        SiteLocale,
        PageRoute,
        Cta,
        CanonicalEvent,
        MarketingProvider,
        MarketingIntegration,
        LeadFormDefinition,
        SalesTeam,
        SalesTeamMember,
        SavedView,
        LeadSubmission,
        LeadNotificationAttempt,
        ConsentRecord,
        Company,
        Contact,
        CompanyPoolState,
        CompanyContactPoint,
        CustomerSource,
        Opportunity,
        LeadConversion,
        Activity,
        Task,
        LeadEventOutbox,
        LeadEventAttempt,
        LeadEventResult,
        LeadInboundEvent,
        AuditLog,
    )

    @classmethod
    def setUpClass(cls):
        # Independent role rows per test need real hashes, not fresh repeated
        # expensive encodings. Reuse one normal-strength synthetic password
        # encoding; this does not change the application/native/browser hasher.
        cls.fixture_password = make_password('test-password')
        existing = set(connection.introspection.table_names())
        cls.created_models = []
        try:
            with connection.schema_editor() as editor:
                for model in cls.unmanaged_models:
                    if model._meta.db_table not in existing:
                        editor.create_model(model)
                        cls.created_models.append(model)
                        existing.add(model._meta.db_table)
            super().setUpClass()
        except Exception:
            with connection.schema_editor() as editor:
                for model in reversed(cls.created_models):
                    editor.delete_model(model)
            raise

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
        sales_group = Group.objects.create(name=GROUP_BY_ROLE[ROLE_SALES])
        marketing_group = Group.objects.create(name=GROUP_BY_ROLE[ROLE_MARKETING_OPS])
        manager_group = Group.objects.create(name=GROUP_BY_ROLE[ROLE_SALES_MANAGER])
        admin_group = Group.objects.create(name=GROUP_BY_ROLE[ROLE_SYSTEM_ADMIN])
        self.sales = get_user_model().objects.create(
            username='lead-v2-sales',
            email='lead-v2-sales@example.com',
            password=self.fixture_password,
        )
        self.sales.groups.add(sales_group)
        self.other_sales = get_user_model().objects.create(
            username='lead-v2-other-sales',
            email='lead-v2-other-sales@example.com',
            password=self.fixture_password,
        )
        self.other_sales.groups.add(sales_group)
        self.marketing = get_user_model().objects.create(
            username='lead-v2-marketing',
            email='lead-v2-marketing@example.com',
            password=self.fixture_password,
        )
        self.marketing.groups.add(marketing_group)
        self.manager = get_user_model().objects.create(
            username='lead-v2-manager',
            email='lead-v2-manager@example.com',
            password=self.fixture_password,
        )
        self.manager.groups.add(manager_group)
        self.admin = get_user_model().objects.create(
            username='lead-v2-admin',
            email='lead-v2-admin@example.com',
            password=self.fixture_password,
        )
        self.admin.groups.add(admin_group)

        self.site = Site.objects.create(
            code='siteos_demo',
            name='SiteOS Demo',
            base_url='https://example.com',
            default_locale='en',
            enabled=True,
            config_json={},
        )
        self.locale = SiteLocale.objects.create(
            site=self.site,
            locale_code='en',
            label='English',
            direction='ltr',
            is_default=True,
            enabled=True,
            sort_order=10,
        )
        self.form = LeadFormDefinition.objects.create(
            site=self.site,
            locale=self.locale,
            code='sales-inquiry',
            name='Sales inquiry',
            category='sales',
            channel='website',
            scope_type='site',
            scope_value='*',
            status='active',
            contacted_event_name='contacted_lead',
            qualified_event_name='qualified_lead',
            won_event_name='converted',
            capi_enabled=True,
            form_schema={},
            config_json={},
        )
        self.team = SalesTeam.objects.create(
            site=self.site,
            code='primary_sales',
            name='Primary sales',
            enabled=True,
        )
        SalesTeamMember.objects.create(
            team=self.team,
            user=self.sales,
            membership_role='member',
        )
        SalesTeamMember.objects.create(
            team=self.team,
            user=self.other_sales,
            membership_role='member',
        )
        SalesTeamMember.objects.create(
            team=self.team,
            user=self.manager,
            membership_role='manager',
        )
        self.owned_lead = self._lead(
            full_name='Amina Hassan',
            assignee=self.sales,
        )
        self.other_lead = self._lead(
            full_name='Omar Farooq',
            assignee=self.other_sales,
        )

        provider, _ = MarketingProvider.objects.get_or_create(
            code='meta',
            defaults={'name':'Meta', 'enabled':True, 'capabilities':{}},
        )
        MarketingIntegration.objects.create(
            site=self.site,
            provider=provider,
            name='Candidate validation queue',
            routing_mode='legacy_site',  # Existing pre-upgrade integration.
            integration_type='pixel',
            public_id='1234567890',
            enabled=True,
            consent_category='marketing',
            config_json={'validate_only': True},
        )

    def _lead(self, *, full_name, assignee):
        return LeadSubmission.objects.create(
            form=self.form,
            site=self.site,
            locale=self.locale,
            stage='new',
            assignee=assignee,
            team=self.team,
            full_name=full_name,
            email=f'{full_name.split()[0].lower()}@example.com',
            phone='+971500000000',
            company='Beverage Projects',
            country='AE',
            message='Need a 36,000 BPH line.',
            source_url='https://example.com/contact',
            source_channel='meta_ads',
            source_detail='Candidate campaign',
            client_ip='203.0.113.10',
            user_agent='Candidate test browser',
            buyer_currency='USD',
            payload_json={
                'product_category': 'Beverage production line',
                'capacity': '36,000 BPH',
            },
            identifiers_json={},
            utm_json={},
            consent_json={'marketing': True},
            config_json={},
            follow_up_notes='',
            qualification_score=0,
            qualification_json={},
            qualification_notes='',
            notification_status='sent',
            submitted_at=self.now - timedelta(hours=2),
            stage_updated_at=self.now - timedelta(hours=2),
        )

    def _post_data(self, lead, **overrides):
        lead.refresh_from_db()
        values = {
            'expected_updated_at': lead.updated_at.isoformat(),
            'idempotency_token': f'dispose-{lead.pk}-candidate',
            'continue_action': 'stay',
            'current_url': reverse('console:lead_workspace_detail_v2', args=[lead.pk]),
            'next_url': reverse('console:lead_workspace_v2'),
            'stage': 'contacted',
            'qualification_contactable': '1',
            'qualification_company_verified': '1',
            'qualification_project_confirmed': '1',
            'qualification_notes': 'Validated during the first response.',
            'activity_type': 'call',
            'activity_direction': 'outbound',
            'activity_subject': 'First qualification call',
            'activity_body': 'Confirmed project scope and the next action.',
            'follow_up_notes': 'Send the technical questionnaire.',
        }
        values.update(overrides)
        return values

    def _post_json(self, lead, **overrides):
        return self.client.post(
            reverse('console:lead_disposition_v2', args=[lead.pk]),
            self._post_data(lead, **overrides),
            HTTP_ACCEPT='application/json',
        )

    def _conversion_counts(self, lead):
        return {
            'companies': Company.objects.filter(site=self.site).count(),
            'contacts': Contact.objects.filter(site=self.site).count(),
            'opportunities': Opportunity.objects.filter(source_submission=lead).count(),
            'conversions': LeadConversion.objects.filter(submission=lead).count(),
            'activities': Activity.objects.filter(submission=lead).count(),
            'tasks': Task.objects.filter(submission=lead).count(),
            'audits': AuditLog.objects.filter(
                entity_table='lead_submission',
                entity_id=lead.pk,
                action='lead_converted',
            ).count(),
        }

    def _prepare_conversion(self, lead, *, due_at=None):
        LeadSubmission.objects.filter(pk=lead.pk).update(
            stage='qualified',
            next_follow_up_at=due_at,
        )
        lead.refresh_from_db()

    def test_sales_role_can_open_scoped_list_and_detail(self):
        self.client.force_login(self.sales)

        listing = self.client.get(
            reverse('console:lead_workspace_v2'),
            {'q': 'Amina', 'sort': 'name', 'page_size': '20'},
        )
        redirected = urlsplit(listing.url)
        redirected_query = parse_qs(redirected.query)
        detail = self.client.get(
            reverse('console:lead_workspace_detail_v2', args=[self.owned_lead.pk])
        )
        out_of_scope = self.client.get(
            reverse('console:lead_workspace_detail_v2', args=[self.other_lead.pk])
        )

        self.assertEqual(listing.status_code, 302)
        self.assertEqual(
            redirected.path,
            reverse(
                'console:lead_workspace_detail_v2',
                args=[self.owned_lead.pk],
            ),
        )
        self.assertEqual(redirected_query['q'], ['Amina'])
        self.assertEqual(redirected_query['sort'], ['name'])
        self.assertEqual(redirected_query['page_size'], ['20'])
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, 'Amina Hassan')
        self.assertNotContains(detail, 'Omar Farooq')
        self.assertEqual(out_of_scope.status_code, 404)

    def test_queue_ranges_and_persistent_batch_entry_for_full_last_single_and_empty_pages(self):
        rows = [
            self._lead(full_name=f'Density acceptance {index:02d}', assignee=self.sales)
            for index in range(26)
        ]
        self.client.force_login(self.manager)

        for index, page, expected in (
            (0, 1, '第1–25条，共26条'),
            (25, 2, '第26–26条，共26条'),
        ):
            response = self.client.get(
                reverse('console:lead_workspace_detail_v2', args=[rows[index].pk]),
                {
                    'q': 'Density acceptance',
                    'sort': 'name',
                    'page_size': '25',
                    'page': page,
                },
            )
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, expected)
            self.assertContains(response, 'data-nc-open-assignment')
            self.assertContains(response, 'data-nc-assignment-dialog')
            self.assertContains(response, 'data-nc-density="compact"')
            self.assertContains(response, '未选择线索')

        single = self.client.get(
            reverse('console:lead_workspace_detail_v2', args=[rows[0].pk]),
            {'q': 'Density acceptance 00'},
        )
        self.assertContains(single, '第1–1条，共1条')

        empty = self.client.get(
            reverse('console:lead_workspace_v2'),
            {'q': 'no-density-results'},
        )
        self.assertContains(empty, '共0条')
        self.assertNotContains(empty, 'data-nc-open-assignment')

    def test_legacy_get_entry_redirects_only_safe_queue_state_to_v2(self):
        self.client.force_login(self.sales)

        response = self.client.get(
            reverse('console:leads'),
            {
                'tab': 'submissions',
                'q': '  Amina   Hassan  ',
                'stage': 'qualified',
                'lead_locale': 'en',
                'source_channel': 'meta_ads',
                'assignee': str(self.sales.pk),
                'follow_up': 'overdue',
                'page': '2',
                'page_size': '20',
                'next': 'https://attacker.invalid/collect',
                'debug': '1',
            },
        )

        self.assertEqual(response.status_code, 302)
        destination = urlsplit(response.url)
        query = parse_qs(destination.query)
        self.assertEqual(destination.path, reverse('console:lead_workspace_v2'))
        self.assertEqual(query['q'], ['Amina Hassan'])
        self.assertEqual(query['stage'], ['qualified'])
        self.assertEqual(query['language'], ['en'])
        self.assertEqual(query['source'], ['meta_ads'])
        self.assertEqual(query['owner'], [str(self.sales.pk)])
        self.assertEqual(query['sla'], ['overdue'])
        self.assertEqual(query['page'], ['2'])
        self.assertEqual(query['page_size'], ['20'])
        self.assertNotIn('next', query)
        self.assertNotIn('debug', query)

        unrelated_tab = self.client.get(
            reverse('console:leads'),
            {'tab': 'forms', 'q': 'must-not-leak'},
        )
        self.assertEqual(unrelated_tab.status_code, 302)
        self.assertEqual(unrelated_tab.url, reverse('console:lead_workspace_v2'))

        head = self.client.head(reverse('console:leads'))
        self.assertEqual(head.status_code, 302)
        self.assertEqual(head.url, reverse('console:lead_workspace_v2'))

    def test_legacy_non_get_renderer_remains_available_for_compatibility(self):
        self.client.force_login(self.sales)

        response = self.client.post(reverse('console:leads'), {})

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'console/_leads_workspace.html')

    def test_conversion_cta_only_renders_for_an_eligible_unconverted_lead(self):
        self.client.force_login(self.sales)

        not_ready = self.client.get(
            reverse('console:lead_workspace_detail_v2', args=[self.owned_lead.pk])
        )
        self.assertFalse(not_ready.context['workspace']['can_convert'])
        self.assertNotContains(not_ready, 'data-nc-open-conversion')
        self.assertNotContains(not_ready, 'data-nc-conversion-form')

        self._prepare_conversion(self.owned_lead)
        ready = self.client.get(
            reverse('console:lead_workspace_detail_v2', args=[self.owned_lead.pk])
        )
        self.assertTrue(ready.context['workspace']['can_convert'])
        self.assertContains(ready, 'data-nc-open-conversion')
        self.assertContains(ready, 'data-nc-conversion-form')
        self.assertContains(
            ready,
            reverse('console:lead_convert', args=[self.owned_lead.pk]),
        )
        self.assertContains(ready, 'Beverage Projects - Beverage production line')

        converted = self.client.post(
            reverse('console:lead_convert', args=[self.owned_lead.pk]),
            {'opportunity_name': 'Amina bottling project'},
        )
        self.assertEqual(converted.status_code, 200)
        source = CustomerSource.objects.get(submission=self.owned_lead)
        self.assertEqual(source.source_type, 'website_form')
        self.assertEqual(source.intake_method, 'automatic_receive')
        self.assertEqual(source.attribution_json['source_channel'], 'meta_ads')
        after = self.client.get(
            reverse('console:lead_workspace_detail_v2', args=[self.owned_lead.pk])
        )
        self.assertFalse(after.context['workspace']['can_convert'])
        self.assertNotContains(after, 'data-nc-open-conversion')
        self.assertContains(after, 'Amina bottling project')

    def test_legacy_conversion_uses_one_active_owner_in_the_lead_team(self):
        due_at = self.now + timedelta(days=1)
        self._prepare_conversion(self.owned_lead, due_at=due_at)
        self.client.force_login(self.sales)

        response = self.client.post(
            reverse('console:lead_convert', args=[self.owned_lead.pk]),
            {'opportunity_name': 'Amina bottling project'},
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload['created'])
        company = Company.objects.get(pk=payload['company_id'])
        contact = Contact.objects.get(pk=payload['contact_id'])
        opportunity = Opportunity.objects.get(pk=payload['opportunity_id'])
        task = Task.objects.get(submission=self.owned_lead)
        for record in (company, contact, opportunity, task):
            self.assertEqual(record.owner_user_id, self.sales.pk)
            self.assertEqual(record.team_id, self.team.pk)
        self.assertEqual(task.due_at, due_at)
        self.assertTrue(
            Activity.objects.filter(
                submission=self.owned_lead,
                activity_type='conversion',
            ).exists()
        )
        self.assertTrue(
            AuditLog.objects.filter(
                entity_table='lead_submission',
                entity_id=self.owned_lead.pk,
                action='lead_converted',
            ).exists()
        )

    def test_configured_contact_only_inquiry_converts_without_inventing_company_or_name(self):
        self.form.category = 'general'
        self.form.form_schema = {'fields': [
            {'name': 'email', 'type': 'email', 'label': '回复邮箱', 'required': True},
            {'name': 'capacity', 'type': 'text', 'label': '参考编号'},
        ]}
        self.form.save(update_fields=['category', 'form_schema', 'updated_at'])
        self.owned_lead.company = ''
        self.owned_lead.full_name = ''
        self.owned_lead.country = ''
        self.owned_lead.payload_json = {'capacity': 'CASE-007'}
        self.owned_lead.save(update_fields=['company', 'full_name', 'country', 'payload_json', 'updated_at'])
        self._prepare_conversion(self.owned_lead, due_at=self.now + timedelta(days=1))
        company_count = Company.objects.count()
        self.client.force_login(self.sales)
        url = reverse('console:lead_convert', args=[self.owned_lead.pk])
        ready = self.client.get(reverse('console:lead_workspace_detail_v2', args=[self.owned_lead.pk]))
        self.assertTrue(ready.context['workspace']['can_convert'])
        self.assertContains(ready, 'data-nc-open-conversion')
        self.assertEqual(ready.context['workspace']['conversion_opportunity_name'],
                         f'{self.owned_lead.email} - 咨询项目')
        response = self.client.post(url, {})
        self.assertEqual(response.status_code, 200, response.content[:800])
        result = response.json()
        self.assertIsNone(result['company_id'])
        self.assertEqual(Company.objects.count(), company_count)
        contact = Contact.objects.get(pk=result['contact_id'])
        opportunity = Opportunity.objects.get(pk=result['opportunity_id'])
        self.assertIsNone(contact.company_id)
        self.assertEqual(contact.full_name, '')
        self.assertEqual(contact.email, self.owned_lead.email)
        self.assertIsNone(opportunity.company_id)
        self.assertEqual(opportunity.name, f'{self.owned_lead.email} - 咨询项目')
        self.assertEqual(opportunity.capacity_target, 'CASE-007')
        task = Task.objects.get(submission=self.owned_lead)
        self.assertIsNone(task.company_id)
        self.assertEqual(task.contact_id, contact.pk)
        self.assertEqual(task.owner_user_id, self.sales.pk)
        second = self.client.post(url, {})
        self.assertEqual(second.status_code, 200)
        self.assertFalse(second.json()['created'])
        self.assertEqual(second.json()['opportunity_id'], opportunity.pk)
        detail = self.client.get(reverse('console:lead_workspace_detail_v2', args=[self.owned_lead.pk]))
        self.assertContains(detail, '本次未关联企业')
        self.assertNotContains(detail, '企业 · 尚未转换')
        self.assertFalse(detail.context['workspace']['can_convert'])

    def test_conversion_keeps_the_already_planned_next_step_instead_of_duplicating_it(self):
        due_at = self.now + timedelta(days=1)
        self._prepare_conversion(self.owned_lead, due_at=due_at)
        task = Task.objects.create(site=self.site, submission=self.owned_lead, owner_user=self.sales,
            team=self.team, title='已经安排的下一步', description='已保存的说明', due_at=due_at)
        self.client.force_login(self.sales)
        response = self.client.post(reverse('console:lead_convert', args=[self.owned_lead.pk]), {})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Task.objects.filter(submission=self.owned_lead).count(), 1)
        task.refresh_from_db()
        self.assertEqual(task.title, '已经安排的下一步')
        self.assertEqual(task.description, '已保存的说明')
        self.assertEqual(task.status, 'open')
        self.assertEqual(task.opportunity_id, response.json()['opportunity_id'])
        self.assertEqual(task.contact_id, response.json()['contact_id'])
        self.assertEqual(task.opportunity.next_step, '已经安排的下一步')

    def test_conversion_does_not_repurpose_a_closed_next_step(self):
        due_at = self.now + timedelta(days=1)
        self._prepare_conversion(self.owned_lead, due_at=due_at)
        completed = Task.objects.create(site=self.site, submission=self.owned_lead, owner_user=self.sales,
            team=self.team, title='已完成的任务', status='completed', completed_at=self.now,
            outcome='合成验收：本次任务已结束，无外发。', due_at=due_at)
        self.client.force_login(self.sales)
        response = self.client.post(reverse('console:lead_convert', args=[self.owned_lead.pk]), {})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Task.objects.filter(submission=self.owned_lead).count(), 2)
        completed.refresh_from_db()
        self.assertEqual(completed.status, 'completed')
        self.assertIsNone(completed.opportunity_id)

    def test_numeric_zero_parameter_survives_conversion(self):
        self.form.category = 'general'
        self.form.form_schema = {'fields':[
            {'name':'email', 'type':'email', 'label':'邮箱'},
            {'name':'capacity', 'type':'number', 'label':'待处理数量'},
        ]}
        self.form.save(update_fields=['category', 'form_schema', 'updated_at'])
        self.owned_lead.payload_json = {'capacity':0}
        self.owned_lead.save(update_fields=['payload_json', 'updated_at'])
        self._prepare_conversion(self.owned_lead)
        self.client.force_login(self.sales)
        response = self.client.post(reverse('console:lead_convert', args=[self.owned_lead.pk]), {})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Opportunity.objects.get(pk=response.json()['opportunity_id']).capacity_target, '0')

    def test_explicit_legacy_conversion_still_requires_its_company_identity(self):
        self.owned_lead.company = ''
        self.owned_lead.save(update_fields=['company', 'updated_at'])
        self._prepare_conversion(self.owned_lead)
        self.client.force_login(self.sales)
        response = self.client.post(reverse('console:lead_convert', args=[self.owned_lead.pk]), {})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(LeadConversion.objects.filter(submission=self.owned_lead).exists())

    def test_meta_instant_form_conversion_is_not_mislabeled_as_website_form(self):
        lead = self._lead(full_name='Meta Native Lead', assignee=self.sales)
        lead.payload_json = {
            **lead.payload_json,
            'origin': 'meta_instant_form',
        }
        lead.source_detail = 'Meta Instant Form'
        lead.save(update_fields=['payload_json', 'source_detail', 'updated_at'])
        self._prepare_conversion(lead)
        self.client.force_login(self.sales)

        response = self.client.post(
            reverse('console:lead_convert', args=[lead.pk]),
            {'opportunity_name': 'Meta native project'},
        )

        self.assertEqual(response.status_code, 200)
        source = CustomerSource.objects.get(submission=lead)
        self.assertEqual(source.source_type, 'meta_native')
        self.assertEqual(source.intake_method, 'automatic_receive')

    def test_legacy_conversion_rejects_inactive_historical_owner_without_any_writes(self):
        inactive_owner = get_user_model().objects.create_user(
            username='inactive-conversion-owner',
            password='test-password',
            is_active=False,
        )
        SalesTeamMember.objects.create(
            team=self.team,
            user=inactive_owner,
            membership_role='member',
        )
        lead = self._lead(full_name='Inactive Conversion Owner', assignee=inactive_owner)
        self._prepare_conversion(lead)
        before = self._conversion_counts(lead)
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse('console:lead_convert', args=[lead.pk]),
            {'opportunity_name': 'Must not exist'},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('请先重新分配', response.json()['errors']['__all__'][0])
        self.assertEqual(self._conversion_counts(lead), before)

    def test_legacy_conversion_rejects_unassigned_team_lead_instead_of_using_admin(self):
        lead = self._lead(full_name='Unassigned Conversion Lead', assignee=None)
        self._prepare_conversion(lead, due_at=self.now + timedelta(days=1))
        before = self._conversion_counts(lead)
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse('console:lead_convert', args=[lead.pk]),
            {'opportunity_name': 'Must not use the administrator'},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('负责人不可用', response.json()['errors']['__all__'][0])
        self.assertEqual(self._conversion_counts(lead), before)

    def test_legacy_conversion_rejects_owner_outside_the_lead_team(self):
        secondary_team = SalesTeam.objects.create(
            site=self.site,
            code='conversion_secondary',
            name='Conversion secondary team',
            enabled=True,
        )
        outsider = get_user_model().objects.create_user(
            username='conversion-team-outsider',
            password='test-password',
        )
        SalesTeamMember.objects.create(
            team=secondary_team,
            user=outsider,
            membership_role='member',
        )
        lead = self._lead(full_name='Cross Team Conversion Lead', assignee=outsider)
        self._prepare_conversion(lead)
        before = self._conversion_counts(lead)
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse('console:lead_convert', args=[lead.pk]),
            {'opportunity_name': 'Must not cross teams'},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('所属销售团队', response.json()['errors']['__all__'][0])
        self.assertEqual(self._conversion_counts(lead), before)

    def test_legacy_conversion_reauthorizes_scope_after_lock(self):
        secondary_team = SalesTeam.objects.create(
            site=self.site,
            code='conversion_race_team',
            name='Conversion race team',
            enabled=True,
        )
        self._prepare_conversion(self.owned_lead)
        before = self._conversion_counts(self.owned_lead)
        self.client.force_login(self.manager)
        manager = LeadSubmission._default_manager
        real_select_for_update = manager.select_for_update
        transfer_attempted = False

        def transfer_before_lock(*args, **kwargs):
            nonlocal transfer_attempted
            transfer_attempted = True
            LeadSubmission.objects.filter(pk=self.owned_lead.pk).update(team=secondary_team)
            return real_select_for_update(*args, **kwargs)

        with patch.object(
            manager,
            'select_for_update',
            side_effect=transfer_before_lock,
        ):
            response = self.client.post(
                reverse('console:lead_convert', args=[self.owned_lead.pk]),
                {'opportunity_name': 'Race must be hidden'},
            )

        self.assertTrue(transfer_attempted)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self._conversion_counts(self.owned_lead), before)

    def test_legacy_conversion_audit_failure_rolls_back_every_domain_write(self):
        self._prepare_conversion(
            self.owned_lead,
            due_at=self.now + timedelta(days=1),
        )
        before = self._conversion_counts(self.owned_lead)
        self.client.force_login(self.sales)
        self.client.raise_request_exception = False

        with patch(
            'console.sales_views.record_audit',
            side_effect=RuntimeError('simulated conversion audit failure'),
        ):
            response = self.client.post(
                reverse('console:lead_convert', args=[self.owned_lead.pk]),
                {'opportunity_name': 'Atomic conversion'},
            )

        self.assertEqual(response.status_code, 500)
        self.assertEqual(self._conversion_counts(self.owned_lead), before)

    def test_marketing_ops_is_rejected_by_middleware_for_every_v2_route(self):
        self.client.force_login(self.marketing)

        responses = (
            self.client.get(reverse('console:lead_workspace_v2')),
            self.client.get(
                reverse(
                    'console:lead_workspace_detail_v2',
                    args=[self.owned_lead.pk],
                )
            ),
            self.client.post(
                reverse('console:lead_disposition_v2', args=[self.owned_lead.pk]),
                {},
            ),
            self.client.post(reverse('console:lead_bulk_assign_v2'), {}),
        )

        self.assertEqual([response.status_code for response in responses], [403, 403, 403, 403])

    def test_sales_cannot_dispose_an_out_of_scope_record(self):
        self.client.force_login(self.sales)

        response = self._post_json(self.other_lead)

        self.assertEqual(response.status_code, 404)
        self.other_lead.refresh_from_db()
        self.assertEqual(self.other_lead.stage, 'new')
        self.assertFalse(Activity.objects.filter(submission=self.other_lead).exists())
        self.assertFalse(Task.objects.filter(submission=self.other_lead).exists())

    def test_success_json_atomically_writes_activity_qualification_task_and_real_queue(self):
        self.client.force_login(self.sales)
        due_at = self.now + timedelta(days=1)

        with self.captureOnCommitCallbacks(execute=True):
            with patch(
                'leads.lead_workflow_services.dispatch_outbox_event',
                return_value=True,
            ) as dispatcher:
                response = self._post_json(
                    self.owned_lead,
                    create_task='1',
                    task_title='Send technical questionnaire',
                    task_due_at=due_at.isoformat(),
                    task_type='follow_up',
                    task_priority='high',
                    task_description='Confirm utility and footprint requirements.',
                )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload['ok'])
        self.assertTrue(payload['current_updated_at'])
        self.assertEqual(payload['dispatch_scheduled'], 1)
        self.assertEqual(payload['idempotency_mode'], 'database_write_deduplication_only')
        self.assertIn('进入发送队列', payload['message'])

        self.owned_lead.refresh_from_db()
        self.assertEqual(self.owned_lead.stage, 'contacted')
        self.assertEqual(self.owned_lead.qualification_score, 60)
        self.assertEqual(
            self.owned_lead.qualification_json,
            {
                'contactable': True,
                'company_verified': True,
                'project_confirmed': True,
                'technical_fit': False,
                'next_step_confirmed': False,
            },
        )
        activity = Activity.objects.get(submission=self.owned_lead)
        self.assertEqual(activity.subject, 'First qualification call')
        self.assertEqual(activity.metadata_json['workflow'], 'lead_disposition_v2')
        task = Task.objects.get(submission=self.owned_lead)
        self.assertEqual(task.title, 'Send technical questionnaire')
        self.assertEqual(task.status, 'open')
        self.assertEqual(task.owner_user_id, self.sales.pk)
        outbox = LeadEventOutbox.objects.get(submission=self.owned_lead)
        self.assertEqual(outbox.status, 'pending')
        self.assertEqual(outbox.stage_key, 'contacted')
        self.assertEqual(outbox.delivery_mode, 'validation')
        self.assertEqual(AuditLog.objects.filter(action='lead_disposed_v2').count(), 1)
        dispatcher.assert_called_once()

        rendered = self.client.get(
            reverse('console:lead_workspace_detail_v2', args=[self.owned_lead.pk])
        )
        self.assertEqual(rendered.status_code, 200)
        workspace = rendered.context['workspace']
        self.assertEqual(workspace['task_total'], 1)
        self.assertEqual(workspace['selected']['next_step']['source'], 'task')
        self.assertEqual(
            workspace['selected']['next_step']['title'],
            'Send technical questionnaire',
        )
        self.assertIn(
            'Send technical questionnaire',
            workspace['selected']['next_step']['text'],
        )

    def test_stale_optimistic_lock_returns_409_without_writes(self):
        self.client.force_login(self.sales)
        stale = self.owned_lead.updated_at - timedelta(seconds=1)

        response = self._post_json(
            self.owned_lead,
            expected_updated_at=stale.isoformat(),
        )

        self.assertEqual(response.status_code, 409)
        payload = response.json()
        self.assertFalse(payload['ok'])
        self.assertEqual(payload['code'], 'lead_concurrent_update')
        self.assertTrue(payload['current_updated_at'])
        self.owned_lead.refresh_from_db()
        self.assertEqual(self.owned_lead.stage, 'new')
        self.assertFalse(Activity.objects.filter(submission=self.owned_lead).exists())
        self.assertFalse(Task.objects.filter(submission=self.owned_lead).exists())
        self.assertFalse(LeadEventOutbox.objects.filter(submission=self.owned_lead).exists())

    def test_assignment_change_requires_assign_capability(self):
        self.client.force_login(self.sales)

        response = self._post_json(
            self.owned_lead,
            assignee_id=str(self.other_sales.pk),
        )

        self.assertEqual(response.status_code, 403)
        self.owned_lead.refresh_from_db()
        self.assertEqual(self.owned_lead.assignee_id, self.sales.pk)
        self.assertFalse(Activity.objects.filter(submission=self.owned_lead).exists())

    def test_malformed_assignment_id_is_a_400_contract_error_not_a_500(self):
        self.client.force_login(self.sales)

        response = self._post_json(self.owned_lead, assignee_id='not-an-integer')

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['code'], 'invalid_id')
        self.owned_lead.refresh_from_db()
        self.assertEqual(self.owned_lead.assignee_id, self.sales.pk)
        self.assertFalse(Activity.objects.filter(submission=self.owned_lead).exists())

    def test_tampered_buyer_value_and_currency_return_400_without_database_writes(self):
        self.client.force_login(self.sales)
        invalid_cases = (
            ({'buyer_value': '12345678901.23'}, 'buyer_value_precision_invalid'),
            ({'buyer_value': '1.234'}, 'buyer_value_precision_invalid'),
            ({'buyer_value': '-1'}, 'buyer_value_negative'),
            ({'buyer_value': 'Infinity'}, 'buyer_value_not_finite'),
            ({'buyer_value': 'NaN'}, 'buyer_value_not_finite'),
            ({'buyer_currency': 'ABCDEFGHI'}, 'buyer_currency_invalid'),
            ({'buyer_currency': 'USD/JPY'}, 'buyer_currency_invalid'),
            ({'buyer_currency': 'US1'}, 'buyer_currency_invalid'),
        )

        for overrides, expected_code in invalid_cases:
            with self.subTest(overrides=overrides):
                response = self._post_json(self.owned_lead, **overrides)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()['code'], expected_code)
                self.owned_lead.refresh_from_db()
                self.assertEqual(self.owned_lead.stage, 'new')
                self.assertIsNone(self.owned_lead.buyer_value)
                self.assertEqual(self.owned_lead.buyer_currency, 'USD')
                self.assertFalse(Activity.objects.filter(submission=self.owned_lead).exists())
                self.assertFalse(Task.objects.filter(submission=self.owned_lead).exists())
                self.assertFalse(
                    AuditLog.objects.filter(
                        entity_table='lead_submission',
                        entity_id=self.owned_lead.pk,
                    ).exists()
                )

    def test_crafted_text_overflow_returns_400_and_rolls_back_the_whole_disposition(self):
        self.client.force_login(self.sales)
        self.owned_lead.refresh_from_db()
        original_updated_at = self.owned_lead.updated_at
        invalid_cases = (
            (
                {'activity_subject': 'x' * (ACTIVITY_SUBJECT_MAX_LENGTH + 1)},
                'activity_subject_too_long',
            ),
            (
                {
                    'create_task': '1',
                    'task_title': 'x' * (TASK_TITLE_MAX_LENGTH + 1),
                    'task_due_at': (self.now + timedelta(days=1)).isoformat(),
                },
                'task_title_too_long',
            ),
            (
                {'follow_up_notes': 'x' * (FOLLOW_UP_NOTES_MAX_LENGTH + 1)},
                'follow_up_notes_too_long',
            ),
            (
                {'qualification_notes': 'x' * (QUALIFICATION_NOTES_MAX_LENGTH + 1)},
                'qualification_notes_too_long',
            ),
        )

        for overrides, expected_code in invalid_cases:
            with self.subTest(expected_code=expected_code):
                response = self._post_json(self.owned_lead, **overrides)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()['code'], expected_code)
                self.owned_lead.refresh_from_db()
                self.assertEqual(self.owned_lead.stage, 'new')
                self.assertEqual(self.owned_lead.updated_at, original_updated_at)
                self.assertFalse(Activity.objects.filter(submission=self.owned_lead).exists())
                self.assertFalse(Task.objects.filter(submission=self.owned_lead).exists())
                self.assertFalse(
                    AuditLog.objects.filter(
                        entity_table='lead_submission',
                        entity_id=self.owned_lead.pk,
                    ).exists()
                )

    def test_inactive_historical_owner_cannot_receive_a_new_open_task(self):
        inactive_owner = get_user_model().objects.create_user(
            username='inactive-task-owner',
            password='test-password',
            is_active=False,
        )
        SalesTeamMember.objects.create(
            team=self.team,
            user=inactive_owner,
            membership_role='member',
        )
        legacy_lead = self._lead(full_name='Inactive Task Owner Lead', assignee=inactive_owner)
        self.client.force_login(self.admin)
        response = self._post_json(
            legacy_lead,
            assignee_id=str(inactive_owner.pk),
            create_task='1',
            task_title='Follow up with inactive owner',
            task_due_at=(self.now + timedelta(days=1)).isoformat(),
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()['code'],
            'task_owner_inactive_requires_reassignment',
        )
        self.assertIn('先重新分配负责人', response.json()['message'])
        legacy_lead.refresh_from_db()
        self.assertEqual(legacy_lead.stage, 'new')
        self.assertEqual(legacy_lead.assignee_id, inactive_owner.pk)
        self.assertFalse(Activity.objects.filter(submission=legacy_lead).exists())
        self.assertFalse(Task.objects.filter(submission=legacy_lead).exists())
        self.assertFalse(
            AuditLog.objects.filter(entity_table='lead_submission', entity_id=legacy_lead.pk).exists()
        )

    def test_task_completion_and_cancellation_recompute_the_lead_follow_up_deadline(self):
        first_due = self.now + timedelta(hours=1)
        second_due = self.now + timedelta(hours=2)
        first = Task.objects.create(
            site=self.site,
            submission=self.owned_lead,
            owner_user=self.sales,
            team=self.team,
            created_by_user=self.sales,
            title='First actionable task',
            status='open',
            due_at=first_due,
        )
        second = Task.objects.create(
            site=self.site,
            submission=self.owned_lead,
            owner_user=self.sales,
            team=self.team,
            created_by_user=self.sales,
            title='Second actionable task',
            status='in_progress',
            due_at=second_due,
        )
        LeadSubmission.objects.filter(pk=self.owned_lead.pk).update(
            next_follow_up_at=first_due,
        )
        self.client.force_login(self.sales)

        response = self.client.post(
            reverse('console:task_complete', args=[first.pk]),
            {'outcome': 'Done', 'version': task_version_token(first.updated_at)},
        )
        self.assertEqual(response.status_code, 200)
        self.owned_lead.refresh_from_db()
        self.assertEqual(self.owned_lead.next_follow_up_at, second_due)

        response = self.client.post(
            reverse('console:task_complete', args=[second.pk]),
            {'outcome': 'Done', 'version': task_version_token(second.updated_at)},
        )
        self.assertEqual(response.status_code, 200)
        self.owned_lead.refresh_from_db()
        self.assertIsNone(self.owned_lead.next_follow_up_at)

        cancelled_due = self.now + timedelta(hours=3)
        cancelled = Task.objects.create(
            site=self.site,
            submission=self.owned_lead,
            owner_user=self.sales,
            team=self.team,
            created_by_user=self.sales,
            title='Cancelled actionable task',
            status='open',
            due_at=cancelled_due,
        )
        LeadSubmission.objects.filter(pk=self.owned_lead.pk).update(
            next_follow_up_at=cancelled_due,
        )
        cancel_task(task_id=cancelled.pk, actor=self.sales, outcome='No longer needed')
        cancelled.refresh_from_db()
        self.owned_lead.refresh_from_db()
        self.assertEqual(cancelled.status, 'canceled')
        self.assertIsNone(self.owned_lead.next_follow_up_at)

    def test_terminal_task_states_cannot_be_rewritten(self):
        canceled_at = self.now - timedelta(hours=2)
        canceled = Task.objects.create(
            site=self.site,
            submission=self.owned_lead,
            owner_user=self.sales,
            team=self.team,
            created_by_user=self.sales,
            title='Canceled terminal task',
            status='canceled',
            due_at=self.now + timedelta(hours=1),
            completed_at=canceled_at,
            outcome='Customer withdrew the request',
        )
        self.client.force_login(self.sales)
        before_activity_count = Activity.objects.filter(submission=self.owned_lead).count()
        before_audit_count = AuditLog.objects.filter(
            entity_table='crm_task',
            entity_id=canceled.pk,
        ).count()

        response = self.client.post(
            reverse('console:task_complete', args=[canceled.pk]),
            {
                'outcome': 'Must not reopen the terminal decision',
                'version': task_version_token(canceled.updated_at),
            },
        )

        self.assertEqual(response.status_code, 409)
        self.assertIn('不能改写终态历史', response.json()['errors']['__all__'][0])
        canceled.refresh_from_db()
        self.assertEqual(canceled.status, 'canceled')
        self.assertEqual(canceled.completed_at, canceled_at)
        self.assertEqual(canceled.outcome, 'Customer withdrew the request')
        self.assertEqual(
            Activity.objects.filter(submission=self.owned_lead).count(),
            before_activity_count,
        )
        self.assertEqual(
            AuditLog.objects.filter(
                entity_table='crm_task',
                entity_id=canceled.pk,
            ).count(),
            before_audit_count,
        )

        completed_at = self.now - timedelta(hours=1)
        completed = Task.objects.create(
            site=self.site,
            submission=self.owned_lead,
            owner_user=self.sales,
            team=self.team,
            created_by_user=self.sales,
            title='Completed terminal task',
            status='completed',
            due_at=self.now + timedelta(hours=2),
            completed_at=completed_at,
            outcome='Delivered the quotation',
        )
        with self.assertRaisesMessage(ValidationError, '不能改写为另一终态'):
            cancel_task(
                task_id=completed.pk,
                actor=self.sales,
                outcome='Must not cancel completed work',
            )
        completed.refresh_from_db()
        self.assertEqual(completed.status, 'completed')
        self.assertEqual(completed.completed_at, completed_at)
        self.assertEqual(completed.outcome, 'Delivered the quotation')

    def test_different_terminal_request_reports_conflict_without_writing(self):
        completed_at = self.now - timedelta(hours=1)
        task = Task.objects.create(
            site=self.site,
            submission=self.owned_lead,
            owner_user=self.sales,
            team=self.team,
            created_by_user=self.sales,
            title='Already completed task',
            status='completed',
            due_at=self.now + timedelta(hours=1),
            completed_at=completed_at,
            outcome='Original immutable outcome',
        )
        self.client.force_login(self.sales)

        response = self.client.post(
            reverse('console:task_complete', args=[task.pk]),
            {
                'outcome': 'Late retry must not overwrite',
                'version': task_version_token(task.updated_at),
            },
        )

        self.assertEqual(response.status_code, 409)
        self.assertIn('不能改写终态历史', response.json()['errors']['__all__'][0])
        task.refresh_from_db()
        self.assertEqual(task.completed_at, completed_at)
        self.assertEqual(task.outcome, 'Original immutable outcome')
        self.assertFalse(
            Activity.objects.filter(
                submission=self.owned_lead,
                activity_type='task',
                subject__contains='Already completed task',
            ).exists()
        )
        self.assertFalse(
            AuditLog.objects.filter(
                entity_table='crm_task',
                entity_id=task.pk,
                action='crm_task_completed',
            ).exists()
        )

    def test_new_task_keeps_an_existing_earlier_actionable_deadline(self):
        earlier_due = self.now + timedelta(days=1)
        later_due = self.now + timedelta(days=7)
        Task.objects.create(
            site=self.site,
            submission=self.owned_lead,
            owner_user=self.sales,
            team=self.team,
            created_by_user=self.sales,
            title='Existing urgent follow-up',
            status='in_progress',
            due_at=earlier_due,
        )
        LeadSubmission.objects.filter(pk=self.owned_lead.pk).update(
            next_follow_up_at=earlier_due,
        )
        self.client.force_login(self.sales)

        response = self._post_json(
            self.owned_lead,
            create_task='1',
            task_title='Later technical follow-up',
            task_due_at=later_due.isoformat(),
        )

        self.assertEqual(response.status_code, 200)
        self.owned_lead.refresh_from_db()
        self.assertEqual(self.owned_lead.next_follow_up_at, earlier_due)
        self.assertEqual(
            list(
                Task.objects.filter(
                    submission=self.owned_lead,
                    status__in=('open', 'in_progress'),
                ).values_list('due_at', flat=True)
            ),
            [earlier_due, later_due],
        )

    def test_task_create_rejects_owner_from_another_managed_team(self):
        secondary_team = SalesTeam.objects.create(
            site=self.site,
            code='secondary_sales',
            name='Secondary sales',
            enabled=True,
        )
        SalesTeamMember.objects.create(
            team=secondary_team,
            user=self.manager,
            membership_role='manager',
        )
        secondary_sales = get_user_model().objects.create_user(
            username='secondary-team-sales',
            email='secondary-team-sales@example.com',
            password='test-password',
        )
        secondary_sales.groups.add(
            Group.objects.get(name=GROUP_BY_ROLE[ROLE_SALES])
        )
        SalesTeamMember.objects.create(
            team=secondary_team,
            user=secondary_sales,
            membership_role='member',
        )
        self.client.force_login(self.manager)

        response = self.client.post(
            reverse('console:task_create'),
            {
                'target_type': 'lead',
                'target_id': str(self.owned_lead.pk),
                'title': 'Cross-team task must be rejected',
                'task_type': 'follow_up',
                'priority': 'normal',
                'owner_user': str(secondary_sales.pk),
                'due_at': (self.now + timedelta(hours=4)).strftime('%Y-%m-%dT%H:%M'),
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('owner_user', response.json()['errors'])
        self.assertFalse(
            Task.objects.filter(
                submission=self.owned_lead,
                title='Cross-team task must be rejected',
            ).exists()
        )

    def test_task_complete_rolls_back_task_activity_sla_and_audit_together(self):
        due_at = self.now + timedelta(hours=1)
        task = Task.objects.create(
            site=self.site,
            submission=self.owned_lead,
            owner_user=self.sales,
            team=self.team,
            created_by_user=self.sales,
            title='Atomic completion task',
            status='open',
            due_at=due_at,
        )
        LeadSubmission.objects.filter(pk=self.owned_lead.pk).update(
            next_follow_up_at=due_at,
        )
        self.client.force_login(self.sales)
        self.client.raise_request_exception = False

        with patch(
            'console.audit.record_audit',
            side_effect=RuntimeError('simulated audit failure'),
        ):
            response = self.client.post(
                reverse('console:task_complete', args=[task.pk]),
                {'outcome': 'Done', 'version': task_version_token(task.updated_at)},
            )

        self.assertEqual(response.status_code, 500)
        task.refresh_from_db()
        self.owned_lead.refresh_from_db()
        self.assertEqual(task.status, 'open')
        self.assertIsNone(task.completed_at)
        self.assertEqual(task.outcome, '')
        self.assertEqual(self.owned_lead.next_follow_up_at, due_at)
        self.assertFalse(
            Activity.objects.filter(
                submission=self.owned_lead,
                activity_type='task',
                subject__contains='Atomic completion task',
            ).exists()
        )
        self.assertFalse(
            AuditLog.objects.filter(
                entity_table='crm_task',
                entity_id=task.pk,
                action='crm_task_completed',
            ).exists()
        )

    def test_task_complete_reauthorizes_the_current_owner_after_lock(self):
        task = Task.objects.create(
            site=self.site,
            submission=self.owned_lead,
            owner_user=self.sales,
            team=self.team,
            created_by_user=self.sales,
            title='Ownership race task',
            status='open',
            due_at=self.now + timedelta(hours=2),
        )
        self.client.force_login(self.sales)
        manager = Task._default_manager
        real_select_for_update = manager.select_for_update
        transfer_attempted = False

        def transfer_before_lock(*args, **kwargs):
            nonlocal transfer_attempted
            transfer_attempted = True
            Task.objects.filter(pk=task.pk).update(owner_user=self.other_sales)
            return real_select_for_update(*args, **kwargs)

        with patch.object(
            manager,
            'select_for_update',
            side_effect=transfer_before_lock,
        ):
            response = self.client.post(
                reverse('console:task_complete', args=[task.pk]),
                {
                    'outcome': 'Must not complete after reassignment',
                    'version': task_version_token(task.updated_at),
                },
            )

        self.assertTrue(transfer_attempted)
        self.assertEqual(response.status_code, 404)
        task.refresh_from_db()
        self.assertEqual(task.status, 'open')
        self.assertIsNone(task.completed_at)
        self.assertFalse(
            Activity.objects.filter(
                submission=self.owned_lead,
                activity_type='task',
                subject__contains='Ownership race task',
            ).exists()
        )
        self.assertFalse(
            AuditLog.objects.filter(
                entity_table='crm_task',
                entity_id=task.pk,
                action='crm_task_completed',
            ).exists()
        )

    def test_external_redirect_candidates_are_replaced_by_canonical_detail_url(self):
        self.client.force_login(self.sales)

        with patch(
            'leads.lead_workflow_services.dispatch_outbox_event',
            return_value=True,
        ):
            response = self._post_json(
                self.owned_lead,
                current_url='https://attacker.invalid/collect',
                next_url='//attacker.invalid/next',
                continue_action='next',
            )

        self.assertEqual(response.status_code, 200)
        redirect_url = response.json()['redirect_url']
        self.assertEqual(
            redirect_url,
            reverse(
                'console:lead_workspace_detail_v2',
                args=[self.owned_lead.pk],
            ),
        )
        self.assertNotIn('attacker.invalid', redirect_url)

    def test_next_without_a_next_url_uses_stable_current_detail_and_drops_default_noise(self):
        self.client.force_login(self.sales)
        data = self._post_data(
            self.owned_lead,
            continue_action='next',
            current_url=(
                f'{reverse("console:lead_workspace_detail_v2", args=[self.owned_lead.pk])}'
                '?stage=new&language=all&source=all&owner=all&sla=all'
            ),
            q='Amina',
            stage_filter='all',
            language='all',
            source='all',
            owner='all',
            sla='all',
            sort='sla',
            page='1',
            page_size='25',
        )
        data.pop('next_url')

        with patch(
            'leads.lead_workflow_services.dispatch_outbox_event',
            return_value=True,
        ):
            response = self.client.post(
                reverse('console:lead_disposition_v2', args=[self.owned_lead.pk]),
                data,
                HTTP_ACCEPT='application/json',
            )

        self.assertEqual(response.status_code, 200)
        redirected = urlsplit(response.json()['redirect_url'])
        self.assertEqual(
            redirected.path,
            reverse('console:lead_workspace_detail_v2', args=[self.owned_lead.pk]),
        )
        self.assertEqual(
            parse_qs(redirected.query),
            {
                'sort': ['sla'],
                'page': ['1'],
                'page_size': ['25'],
            },
        )
        self.assertEqual(self.client.get(response.json()['redirect_url']).status_code, 200)

    def test_assignment_choices_match_team_inference_and_exclude_non_members(self):
        second_team = SalesTeam.objects.create(
            site=self.site,
            code='secondary_sales',
            name='Secondary sales',
            enabled=True,
        )
        SalesTeamMember.objects.create(
            team=second_team,
            user=self.manager,
            membership_role='manager',
        )
        SalesTeamMember.objects.create(
            team=second_team,
            user=self.other_sales,
            membership_role='member',
        )
        secondary_only = get_user_model().objects.create_user(
            username='secondary-only',
            password='test-password',
        )
        SalesTeamMember.objects.create(
            team=second_team,
            user=secondary_only,
            membership_role='member',
        )

        team_bound = self.owned_lead
        admin_team_bound_ids = set(
            assignable_assignee_queryset_for_lead(self.admin, team_bound)
            .values_list('id', flat=True)
        )
        self.assertIn(self.sales.id, admin_team_bound_ids)
        self.assertIn(self.other_sales.id, admin_team_bound_ids)
        self.assertNotIn(secondary_only.id, admin_team_bound_ids)
        self.assertNotIn(self.admin.id, admin_team_bound_ids)
        self.assertNotIn(self.marketing.id, admin_team_bound_ids)

        unteamed = self._lead(full_name='No Team Lead', assignee=self.manager)
        unteamed.team = None
        unteamed.save(update_fields=['team'])
        admin_unteamed_ids = set(
            assignable_assignee_queryset_for_lead(self.admin, unteamed)
            .values_list('id', flat=True)
        )
        manager_unteamed_ids = set(
            assignable_assignee_queryset_for_lead(self.manager, unteamed)
            .values_list('id', flat=True)
        )
        self.assertIn(self.sales.id, admin_unteamed_ids)
        self.assertIn(secondary_only.id, admin_unteamed_ids)
        self.assertNotIn(self.other_sales.id, admin_unteamed_ids)
        self.assertNotIn(self.manager.id, admin_unteamed_ids)
        self.assertEqual(manager_unteamed_ids, admin_unteamed_ids)

    def test_inactive_historical_owner_is_marked_and_preserved_on_unrelated_save(self):
        inactive_owner = get_user_model().objects.create_user(
            username='former-sales-owner',
            password='test-password',
            is_active=False,
        )
        SalesTeamMember.objects.create(
            team=self.team,
            user=inactive_owner,
            membership_role='member',
        )
        legacy_lead = self._lead(full_name='Legacy Owner Lead', assignee=inactive_owner)
        self.client.force_login(self.admin)

        detail = self.client.get(
            reverse('console:lead_workspace_detail_v2', args=[legacy_lead.pk])
        )
        self.assertEqual(detail.status_code, 200)
        selected_owner = detail.context['workspace']['selected_owner']
        self.assertEqual(selected_owner.id, inactive_owner.id)
        self.assertTrue(selected_owner.current_only)
        self.assertIn('已停用，仅保留', selected_owner.label)

        with patch(
            'leads.lead_workflow_services.dispatch_outbox_event',
            return_value=True,
        ):
            response = self._post_json(
                legacy_lead,
                assignee_id=str(inactive_owner.id),
            )
        self.assertEqual(response.status_code, 200)
        legacy_lead.refresh_from_db()
        self.assertEqual(legacy_lead.assignee_id, inactive_owner.id)

    def test_stay_redirect_drops_filters_invalidated_by_the_saved_stage(self):
        self.client.force_login(self.sales)
        lead = self._lead(full_name='Daniel Rivera', assignee=self.sales)
        detail_path = reverse(
            'console:lead_workspace_detail_v2',
            args=[lead.pk],
        )
        current_url = (
            f'{detail_path}?stage=new&owner=mine&sla=overdue&sort=sla'
            '&page=2&page_size=25&q=Daniel'
        )

        with patch(
            'leads.lead_workflow_services.dispatch_outbox_event',
            return_value=True,
        ):
            response = self._post_json(
                lead,
                current_url=current_url,
                continue_action='stay',
                stage='contacted',
                stage_filter='new',
                owner='mine',
                sla='overdue',
                sort='sla',
                page='2',
                page_size='25',
                q='Daniel',
            )

        self.assertEqual(response.status_code, 200)
        redirect_url = response.json()['redirect_url']
        redirected = urlsplit(redirect_url)
        query = parse_qs(redirected.query)
        self.assertEqual(redirected.path, detail_path)
        self.assertEqual(
            query,
            {
                'sort': ['sla'],
                'page': ['2'],
                'page_size': ['25'],
            },
        )
        self.assertNotIn('stage', query)
        self.assertNotIn('owner', query)
        self.assertNotIn('sla', query)
        self.assertNotIn('q', query)

        destination = self.client.get(redirect_url)
        self.assertEqual(destination.status_code, 200)
        self.assertContains(destination, 'Daniel Rivera')

    def test_success_redirect_drops_query_that_only_matched_mutated_notes(self):
        self.client.force_login(self.sales)
        self.owned_lead.follow_up_notes = 'mutable-only-search-token'
        self.owned_lead.save(update_fields=['follow_up_notes'])
        detail_path = reverse(
            'console:lead_workspace_detail_v2',
            args=[self.owned_lead.pk],
        )
        current_url = f'{detail_path}?q=mutable-only-search-token&sort=sla&page=1&page_size=25'

        with patch(
            'leads.lead_workflow_services.dispatch_outbox_event',
            return_value=True,
        ):
            response = self._post_json(
                self.owned_lead,
                current_url=current_url,
                q='mutable-only-search-token',
                sort='sla',
                page='1',
                page_size='25',
                follow_up_notes='replacement text no longer matching',
            )

        self.assertEqual(response.status_code, 200)
        redirect_url = response.json()['redirect_url']
        self.assertNotIn('q=', redirect_url)
        self.assertEqual(self.client.get(redirect_url).status_code, 200)

    @override_settings(VORNTEK_BRAND_NAME='Example Console')
    def test_list_and_detail_each_have_one_h1_and_only_the_v2_shell_assets(self):
        self.client.force_login(self.sales)
        responses = (
            self.client.get(
                reverse('console:lead_workspace_v2'),
                {'q': 'definitely-no-result'},
            ),
            self.client.get(
                reverse(
                    'console:lead_workspace_detail_v2',
                    args=[self.owned_lead.pk],
                )
            ),
        )
        expected_stylesheets = [
            '/static/console/vendor/tabler/1.4.0/tabler.min.css',
            '/static/console/v2/vorntek-theme.css',
            '/static/console/v2/vorntek-v2.css',
            '/static/console/primary-navigation.css',
            '/static/console/resource-navigation.css',
            '/static/console/session-tools.css',
            '/static/console/v2/lead-workspace.css',
        ]
        expected_scripts = [
            '/static/console/vendor/tabler/1.4.0/tabler.min.js',
            '/static/console/lucide.min.js',
            '/static/console/primary-navigation.js',
            '/static/console/v2/shell.js',
            '/static/console/v2/form-errors.js',
            '/static/console/v2/modal-focus.js',
            '/static/console/resource-navigation.js',
            '/static/console/v2/leads.js',
        ]

        for response in responses:
            with self.subTest(path=response.request['PATH_INFO']):
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, '<title>线索工作区 · Example Console</title>')
                parser = _DocumentContractParser()
                parser.feed(response.content.decode())
                self.assertEqual(parser.h1_count, 1)
                self.assertEqual([urlsplit(href).path for href in parser.stylesheets], expected_stylesheets)
                self.assertEqual([urlsplit(src).path for src in parser.scripts], expected_scripts)
                rendered = response.content.decode()
                self.assertNotIn('admin-shell.css', rendered)
                self.assertNotIn('admin-shell.js', rendered)

    def test_v2_template_exposes_saved_views_and_role_gates_assignment_controls(self):
        detail_url = reverse(
            'console:lead_workspace_detail_v2',
            args=[self.owned_lead.pk],
        )
        self.client.force_login(self.sales)
        sales_response = self.client.get(detail_url)
        self.assertEqual(sales_response.status_code, 200)
        sales_rendered = sales_response.content.decode()
        self.assertIn('data-nc-save-view-form', sales_rendered)
        self.assertIn('data-nc-saved-view-list', sales_rendered)
        self.assertIn('data-nc-draft-alert', sales_rendered)
        self.assertIn('data-nc-draft-restore', sales_rendered)
        self.assertIn('data-nc-draft-discard', sales_rendered)
        self.assertIn('data-nc-conflict-panel', sales_rendered)
        self.assertIn('data-nc-conflict-reload', sales_rendered)
        self.assertIn('data-nc-conflict-discard', sales_rendered)
        self.assertIn(f'data-nc-user-id="{self.sales.pk}"', sales_rendered)
        self.assertIn(f'data-nc-site-id="{self.site.pk}"', sales_rendered)
        self.assertIn('data-nc-list-url=', sales_rendered)
        self.assertIn('for="lead-follow-up-notes"', sales_rendered)
        self.assertIn('id="lead-follow-up-notes"', sales_rendered)
        self.assertNotIn('<time>', sales_rendered)
        self.assertIn('data-nc-logout-form', sales_rendered)
        self.assertNotIn('data-nc-bulk-bar', sales_rendered)
        self.assertNotIn('data-nc-update-owner', sales_rendered)
        self.assertNotIn('nc-create-button', sales_rendered)
        self.assertNotIn(reverse('console:lead_form_create'), sales_rendered)
        self.assertNotIn(reverse('console:article_create'), sales_rendered)
        self.assertNotIn(reverse('console:asset_upload'), sales_rendered)

        self.client.force_login(self.manager)
        manager_response = self.client.get(detail_url)
        self.assertEqual(manager_response.status_code, 200)
        manager_rendered = manager_response.content.decode()
        self.assertIn('data-nc-select-page', manager_rendered)
        self.assertIn('name="record_ids"', manager_rendered)
        self.assertIn('data-nc-bulk-bar', manager_rendered)
        self.assertIn('data-nc-bulk-failures', manager_rendered)
        self.assertIn('data-nc-bulk-failure-count', manager_rendered)
        self.assertIn('data-nc-bulk-failure-list', manager_rendered)
        self.assertIn('data-nc-update-owner', manager_rendered)
        self.assertIn('data-nc-original-assignee', manager_rendered)
        self.assertNotIn('name="assignee_id" aria-label="负责人"', manager_rendered)
        self.assertNotIn('nc-create-button', manager_rendered)

    def test_configured_inquiry_detail_uses_saved_labels_choices_and_extra_fields(self):
        self.form.category = 'general'
        self.form.form_schema = {'fields': [
            {'name': 'email', 'type': 'email', 'label': '回复邮箱', 'enabled': True},
            {'name': 'topic', 'type': 'select', 'label': '服务主题', 'enabled': True,
             'options': [{'value': 'support', 'label': '技术支持'}]},
            {'name': 'capacity', 'type': 'text', 'label': '参考编号', 'enabled': True},
            {'name': 'product_category', 'type': 'text', 'label': '旧字段', 'enabled': False},
        ]}
        self.form.save(update_fields=['category', 'form_schema', 'updated_at'])
        self.owned_lead.payload_json = {'topic': 'support', 'capacity': 'CASE-007',
            'product_category': 'historical-value-retained-in-raw'}
        self.owned_lead.save(update_fields=['payload_json', 'updated_at'])
        self.client.force_login(self.admin)
        response = self.client.get(reverse('console:lead_workspace_detail_v2', args=[self.owned_lead.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<dt>服务主题</dt><dd>技术支持</dd>', html=True)
        self.assertContains(response, '<dt>参考编号</dt><dd>CASE-007</dd>', html=True)
        self.assertNotContains(response, '<dt>产能目标</dt>')
        self.assertNotContains(response, '<dt>容器 / 包装</dt>')
        self.assertContains(response, '需求与服务匹配')
        self.assertEqual(response.context['workspace']['selected']['project_fields'], [
            {'name': 'topic', 'label': '服务主题', 'value': '技术支持'},
            {'name': 'capacity', 'label': '参考编号', 'value': 'CASE-007'},
        ])
        self.owned_lead.refresh_from_db()
        self.assertEqual(self.owned_lead.payload_json['product_category'], 'historical-value-retained-in-raw')

    def test_neutral_defaults_do_not_invent_industrial_requirements_in_crm(self):
        self.form.category = 'general'
        self.form.form_schema = {}
        self.form.save(update_fields=['category', 'form_schema', 'updated_at'])
        self.client.force_login(self.admin)
        response = self.client.get(reverse('console:lead_workspace_detail_v2', args=[self.owned_lead.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['workspace']['selected']['project_fields'], [])
        self.assertNotContains(response, '<dt>产能目标</dt>')
        self.assertNotContains(response, '<dt>容器 / 包装</dt>')
        self.assertNotContains(response, '未填写产能')
        self.assertContains(response, '本次表单未配置额外需求字段')

    def test_legacy_editor_also_projects_the_configured_field_contract(self):
        self.form.category = 'general'
        self.form.form_schema = {'fields': [
            {'name': 'email', 'type': 'email', 'label': '回复邮箱'},
            {'name': 'capacity', 'type': 'text', 'label': '咨询参考号'},
        ]}
        self.form.save(update_fields=['category', 'form_schema', 'updated_at'])
        self.owned_lead.payload_json = {'capacity': 'CASE-008'}
        self.owned_lead.save(update_fields=['payload_json', 'updated_at'])
        self.client.force_login(self.admin)
        response = self.client.get(reverse('console:lead_submission_edit', args=[self.owned_lead.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '咨询参考号')
        self.assertContains(response, 'CASE-008')
        self.assertNotContains(response, '产能目标')
        self.assertNotContains(response, '设备与技术范围匹配')

    def test_industrial_inquiry_has_application_context_in_rendered_crm(self):
        self.owned_lead.payload_json = {
            'business_line': 'gasSensors', 'product_category': 'Gas sensors',
            'application_context': 'Synthetic industrial monitoring',
        }
        self.owned_lead.save(update_fields=['payload_json', 'updated_at'])
        self.client.force_login(self.admin)
        response = self.client.get(reverse('console:lead_workspace_detail_v2', args=[self.owned_lead.pk]))
        self.assertContains(response, 'Gas sensors')
        self.assertContains(response, 'gasSensors')
        self.assertContains(response, 'Synthetic industrial monitoring')
        self.assertContains(response, '应用背景')
        self.assertNotContains(response, '容器 / 包装')
        self.assertEqual(response.context['workspace']['selected']['context_label'], '应用背景')

    def test_detail_exposes_project_consent_trace_and_warns_when_assignment_has_no_candidates(self):
        self.owned_lead.payload_json = {
            'inquiry_type': 'New complete line',
            'product_category': 'Bottled water',
            'container_package': '500 ml PET',
            'capacity': '12,000 BPH',
            'timeline': '3-6 months',
            'project_condition': 'New factory / new line',
        }
        self.owned_lead.consent_json = {
            'contact': True,
            'privacy_notice': True,
            'marketing': False,
        }
        self.owned_lead.save(update_fields=['payload_json', 'consent_json', 'updated_at'])
        ConsentRecord.objects.create(
            submission=self.owned_lead,
            purpose='contact',
            decision='granted',
            source='website_form',
            policy_version='2026-09-04',
            evidence_json={},
        )

        self.client.force_login(self.admin)
        detail_url = reverse('console:lead_workspace_detail_v2', args=[self.owned_lead.pk])
        populated = self.client.get(detail_url)
        self.assertContains(populated, '项目需求')
        self.assertContains(populated, 'New complete line')
        self.assertContains(populated, '500 ml PET')
        self.assertContains(populated, '权限与同意')
        self.assertContains(populated, '2026-09-04')
        self.assertContains(populated, '技术追踪')
        self.assertContains(populated, 'value="call" checked')
        self.assertContains(populated, 'value="首次联系"')

        SalesTeamMember.objects.all().delete()
        blocked = self.client.get(detail_url)
        self.assertContains(blocked, 'data-nc-assignment-readiness')
        self.assertContains(blocked, '负责人配置未就绪')
        self.assertContains(blocked, reverse('console:system_teams'))

    def test_v2_selection_restore_rejects_non_array_session_data(self):
        source = (
            Path(__file__).resolve().parent
            / 'static'
            / 'console'
            / 'v2'
            / 'leads.js'
        ).read_text(encoding='utf-8')
        self.assertIn('Array.isArray(storedSelection)', source)
        self.assertIn('/^\\d+$/.test(id) && allowedIds.has(id)', source)

    def test_v2_disposition_draft_source_contract_guards_user_input(self):
        source = (
            Path(__file__).resolve().parent
            / 'static'
            / 'console'
            / 'v2'
            / 'leads.js'
        ).read_text(encoding='utf-8')
        self.assertIn("const draftPrefix = sessionPrefix('draft');", source)
        self.assertIn('const draftKey = draftPrefix ? draftPrefix + recordId :', source)
        self.assertIn("const legacyDraft = /^nc:leads:v2:draft:\\d+$/;", source)
        self.assertIn('purgeLegacyLeadSessionState();', source)
        self.assertIn('initLogoutSessionCleanup();', source)
        self.assertIn("'nc:leads:v2:' + kind + ':' + identity.userId + ':' + identity.siteId + ':'", source)
        dirty_logout = source.index("const dirty = disposition && disposition.dataset.ncDirty === 'true';")
        unresolved_logout = source.index("disposition.dataset.ncUnresolvedDraft === 'true'", dirty_logout)
        confirm_logout = source.index('if ((dirty || unresolved) && !window.confirm(', unresolved_logout)
        cancel_logout = source.index('event.preventDefault();', confirm_logout)
        cleanup_logout = source.index("document.dispatchEvent(new CustomEvent('nc:logout-start'))", cancel_logout)
        self.assertLess(dirty_logout, confirm_logout)
        self.assertLess(unresolved_logout, confirm_logout)
        self.assertLess(confirm_logout, cancel_logout)
        self.assertLess(cancel_logout, cleanup_logout)
        self.assertIn('退出登录将舍弃这条线索尚未保存或未处理的草稿', source)
        self.assertIn("window.addEventListener('beforeunload'", source)
        self.assertIn('serializeEditableDisposition(form)', source)
        self.assertIn('restoreEditableDisposition(form, draft.fields)', source)
        self.assertIn("document.dispatchEvent(new CustomEvent('nc:draft-restored'", source)
        self.assertIn('draftManager.handleConflict(message)', source)
        self.assertIn('draftManager.markSaved(payload.current_updated_at, true)', source)
        self.assertIn('value.version === 1 || value.version === 2', source)
        self.assertIn("submissionState: 'ambiguous'", source)
        self.assertIn('idempotencyToken: idempotencyToken', source)
        self.assertIn('draftManager.beginSubmission(requestFields)', source)
        self.assertIn('draftManager.handleAmbiguousFailure()', source)
        self.assertIn('lateChangedFields(requestFields, currentFields)', source)
        self.assertIn("['draft', 'selection', 'scroll', 'assignment-retry']", source)
        for protected_name in (
            'csrfmiddlewaretoken',
            'expected_updated_at',
            'idempotency_token',
            'continue_action',
            'current_url',
            'next_url',
        ):
            self.assertIn(f"'{protected_name}'", source)

    def test_v2_disposition_submit_freezes_after_snapshot_and_guards_late_changes(self):
        source = (
            Path(__file__).resolve().parent
            / 'static'
            / 'console'
            / 'v2'
            / 'leads.js'
        ).read_text(encoding='utf-8')
        request_body = source.index('const requestBody = new FormData(form);')
        request_fields = source.index('const requestFields = serializeEditableDisposition(form);', request_body)
        request_snapshot = source.index(
            'const requestSnapshot = JSON.stringify(requestFields);',
            request_fields,
        )
        freeze = source.index('setBusy(form, true);', request_snapshot)
        late_change_guard = source.index(
            'if (currentSnapshot !== requestSnapshot)',
            freeze,
        )
        clear_draft = source.index('draftManager.markSaved(payload.current_updated_at', late_change_guard)
        self.assertLess(request_body, request_snapshot)
        self.assertLess(request_body, request_fields)
        self.assertLess(request_fields, request_snapshot)
        self.assertLess(request_snapshot, freeze)
        self.assertLess(freeze, late_change_guard)
        self.assertLess(late_change_guard, clear_draft)
        self.assertIn('body: requestBody', source)
        self.assertNotIn('body: new FormData(form)', source)
        self.assertIn("field.dataset.ncBusyControl === 'true'", source)
        self.assertIn("control.dataset.ncBusyControl = 'true'", source)
        self.assertIn("control.dataset.ncBusyWasDisabled = String(control.disabled)", source)
        self.assertIn("link.dataset.ncBusyLink = 'true'", source)
        self.assertIn("const assignmentControls = qa('[data-nc-select-page]", source)
        self.assertIn("q('[data-nc-bulk-assign][aria-busy=\"true\"]')", source)
        self.assertIn('draftManager.handlePostSubmitChanges(', source)
        self.assertIn('if (!keepLockedForNavigation)', source)

    def test_v2_async_ui_contract_freezes_inputs_and_blocks_navigation_races(self):
        source = (
            Path(__file__).resolve().parent
            / 'static'
            / 'console'
            / 'v2'
            / 'leads.js'
        ).read_text(encoding='utf-8')

        saved_body = source.index('const body = new FormData(form);')
        saved_controls = source.index("const busyControls = qa('input, select, textarea, button', form);", saved_body)
        saved_freeze = source.index('setAsyncControlsBusy(busyControls, true, submit', saved_controls)
        saved_restore = source.index('setAsyncControlsBusy(busyControls, false, submit)', saved_freeze)
        self.assertLess(saved_body, saved_controls)
        self.assertLess(saved_controls, saved_freeze)
        self.assertLess(saved_freeze, saved_restore)

        self.assertIn('const capturedIds = new Set(ids);', source)
        self.assertIn('const assigneeId = String(owner.value);', source)
        self.assertIn('[pageToggle, selectFiltered, owner, clear, assign, trash, restore, openAssignment, closeAssignment]', source)
        self.assertIn("bar.setAttribute('aria-hidden', 'false')", source)
        self.assertIn('if (bulkBusy || !ids.length) return;', source)
        self.assertIn('assignmentDialog.showModal()', source)
        self.assertIn('.filter((item) => capturedIds.has(String(item.id)))', source)
        self.assertIn("writeSessionJson(retryKey, { ownerId: assigneeId, failures: failures })", source)
        self.assertIn('reloadCanonicalLeadQueue(workspace)', source)
        self.assertIn('const busyControls = [select, button];', source)

        self.assertIn("document.addEventListener('click', (event) => {", source)
        self.assertIn("document.addEventListener('submit', (event) => {", source)
        self.assertIn("String(link.target || '').toLowerCase() === '_blank'", source)
        self.assertIn("document.documentElement.dataset.ncDispositionBusy !== 'true'", source)
        self.assertIn('control.form.requestSubmit();', source)
        self.assertNotIn('control.form.submit()', source)

    def test_v2_template_uses_neutral_skip_conversion_and_live_score_semantics(self):
        template_source = (
            Path(__file__).resolve().parent
            / 'templates'
            / 'console'
            / 'v2'
            / 'pages'
            / 'leads.html'
        ).read_text(encoding='utf-8')
        script_source = (
            Path(__file__).resolve().parent
            / 'static'
            / 'console'
            / 'v2'
            / 'leads.js'
        ).read_text(encoding='utf-8')
        self.assertIn('跳过并查看下一条', template_source)
        self.assertNotIn('稍后处理', template_source)
        self.assertNotIn('将创建', template_source)
        self.assertEqual(template_source.count('data-nc-qualification-score'), 2)
        self.assertIn("qa('[data-nc-qualification-score]')", script_source)
        self.assertIn("qa('[data-nc-qualification-progress]')", script_source)
        self.assertIn('showFailures(failures)', script_source)
        self.assertIn("lead.textContent = '线索 #' + id", script_source)

    def test_v2_conversion_modal_and_async_feedback_contract(self):
        template_source = (
            Path(__file__).resolve().parent
            / 'templates'
            / 'console'
            / 'v2'
            / 'pages'
            / 'leads.html'
        ).read_text(encoding='utf-8')
        script_source = (
            Path(__file__).resolve().parent
            / 'static'
            / 'console'
            / 'v2'
            / 'leads.js'
        ).read_text(encoding='utf-8')

        self.assertIn('{% if workspace.can_convert %}', template_source)
        self.assertIn('data-nc-open-conversion', template_source)
        self.assertIn('data-nc-conversion-form', template_source)
        self.assertIn('aria-describedby="lead-conversion-consequence"', template_source)
        self.assertIn('name="opportunity_name"', template_source)
        self.assertIn('data-nc-conversion-feedback', template_source)
        self.assertIn("'X-CSRFToken': csrfToken(form)", script_source)
        self.assertIn('function conversionFailureMessage(payload, status)', script_source)
        self.assertIn('if (status === 409)', script_source)
        self.assertIn("submitLabel.textContent = '重新尝试'", script_source)
        self.assertIn('window.location.reload()', script_source)
        self.assertIn('initLeadConversion();', script_source)
        conversion_source = script_source.split('function initLeadConversion()', 1)[1].split(
            'function initActivityDefaults()',
            1,
        )[0]
        self.assertNotIn('announce(', conversion_source)

    def test_personal_lead_saved_view_is_canonical_and_directly_applicable(self):
        self.client.force_login(self.sales)
        response = self.client.post(
            reverse('console:saved_view_save'),
            {
                'scope': 'leads',
                'name': 'My new Meta leads',
                'filters_json': json.dumps({
                    'q': '  Amina   Hassan ',
                    'stage': 'new',
                    'owner': 'mine',
                    'source': 'meta_ads',
                    'page_size': 20,
                    'redirect': 'https://attacker.invalid/collect',
                }),
                'columns_json': json.dumps(['identity', 'stage', 'owner']),
                'sort_json': json.dumps(['newest']),
            },
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload['ok'])
        saved = SavedView.objects.get(pk=payload['saved_view_id'])
        self.assertEqual(saved.user_id, self.sales.pk)
        self.assertEqual(saved.filters_json, {
            'q': 'Amina Hassan',
            'stage': 'new',
            'source': 'meta_ads',
            'owner': 'mine',
            'page_size': 20,
        })
        self.assertEqual(saved.sort_json, ['newest'])
        apply_url = urlsplit(payload['saved_view']['apply_url'])
        self.assertEqual(apply_url.path, reverse('console:lead_workspace_v2'))
        self.assertNotIn('attacker.invalid', apply_url.query)
        self.assertNotIn('redirect', parse_qs(apply_url.query))
        self.assertEqual(parse_qs(apply_url.query)['sort'], ['newest'])

        detail = self.client.get(
            reverse('console:lead_workspace_detail_v2', args=[self.owned_lead.pk])
        )
        self.assertEqual(detail.status_code, 200)
        workspace_view = detail.context['workspace']['saved_views'][0]
        self.assertEqual(workspace_view['name'], 'My new Meta leads')
        self.assertEqual(workspace_view['apply_url'], payload['saved_view']['apply_url'])
        self.assertEqual(detail.context['workspace']['saved_view']['shareable_teams'], [])

    def test_saved_view_audit_failure_rolls_back_the_view_write(self):
        self.client.force_login(self.sales)
        with (
            patch(
                'console.sales_views.record_audit',
                side_effect=RuntimeError('audit insert failed'),
            ),
            self.assertRaisesRegex(RuntimeError, 'audit insert failed'),
        ):
            self.client.post(
                reverse('console:saved_view_save'),
                {
                    'scope': 'leads',
                    'name': 'Must roll back',
                    'filters_json': json.dumps({'stage': 'new'}),
                    'columns_json': json.dumps(['identity', 'stage']),
                    'sort_json': json.dumps(['sla']),
                },
            )

        self.assertFalse(
            SavedView.objects.filter(
                site=self.site,
                user=self.sales,
                scope='leads',
                name='Must roll back',
            ).exists()
        )

    def test_default_saved_view_conflict_returns_business_error_and_restores_previous_default(self):
        previous = SavedView.objects.create(
            site=self.site,
            user=self.sales,
            scope='leads',
            name='Previous default',
            filters_json={'stage': 'new'},
            columns_json=[],
            sort_json=['sla'],
            is_default=True,
            is_shared=False,
        )
        self.client.force_login(self.sales)

        with patch(
            'console.sales_forms.SavedView.objects.update_or_create',
            side_effect=IntegrityError('simulated partial unique race'),
        ):
            response = self.client.post(
                reverse('console:saved_view_save'),
                {
                    'scope': 'leads',
                    'name': 'Racing default',
                    'filters_json': json.dumps({'stage': 'qualified'}),
                    'columns_json': '[]',
                    'sort_json': json.dumps(['sla']),
                    'is_default': 'on',
                },
            )

        self.assertEqual(response.status_code, 409)
        self.assertIn('并发冲突', response.json()['errors']['__all__'][0])
        previous.refresh_from_db()
        self.assertTrue(previous.is_default)
        self.assertFalse(
            SavedView.objects.filter(
                site=self.site,
                user=self.sales,
                scope='leads',
                name='Racing default',
            ).exists()
        )

    def test_personal_default_saved_view_applies_once_but_explicit_query_wins(self):
        SavedView.objects.create(
            site=self.site,
            user=self.sales,
            scope='leads',
            name='Default new queue',
            filters_json={'q': 'Amina', 'stage': 'new', 'page_size': 20},
            columns_json=[],
            sort_json=['newest'],
            is_default=True,
            is_shared=False,
        )
        self.client.force_login(self.sales)

        default_response = self.client.get(reverse('console:lead_workspace_v2'))
        self.assertEqual(default_response.status_code, 302)
        default_destination = urlsplit(default_response.url)
        self.assertEqual(default_destination.path, reverse('console:lead_workspace_v2'))
        self.assertEqual(parse_qs(default_destination.query), {
            'sort': ['newest'],
            'page': ['1'],
            'page_size': ['20'],
            'q': ['Amina'],
            'stage': ['new'],
        })
        self.assertEqual(self.client.get(default_response.url).status_code, 302)

        explicit = self.client.get(
            reverse('console:lead_workspace_v2'),
            {'sort': 'name', 'page_size': '25'},
        )
        self.assertEqual(explicit.status_code, 302)
        explicit_query = parse_qs(urlsplit(explicit.url).query)
        self.assertEqual(explicit_query['sort'], ['name'])
        self.assertNotIn('q', explicit_query)

    def test_invalid_default_saved_view_falls_back_without_redirect_loop(self):
        SavedView.objects.create(
            site=self.site,
            user=self.sales,
            scope='leads',
            name='Legacy invalid default',
            filters_json={'q': {'nested': '//attacker.invalid'}},
            columns_json=[],
            sort_json=[],
            is_default=True,
            is_shared=False,
        )
        self.client.force_login(self.sales)

        response = self.client.get(reverse('console:lead_workspace_v2'))
        self.assertEqual(response.status_code, 302)
        destination = urlsplit(response.url)
        self.assertEqual(
            destination.path,
            reverse('console:lead_workspace_detail_v2', args=[self.owned_lead.pk]),
        )
        self.assertNotIn('attacker.invalid', response.url)

    def test_team_shared_saved_view_visibility_matches_form_permissions(self):
        self.client.force_login(self.manager)
        created = self.client.post(
            reverse('console:saved_view_save'),
            {
                'scope': 'leads',
                'name': 'Primary team queue',
                'filters_json': json.dumps({'owner': 'unassigned', 'sla': 'overdue'}),
                'columns_json': '[]',
                'sort_json': json.dumps([{'field': 'sla'}]),
                'is_default': 'on',
                'is_shared': 'on',
                'team': str(self.team.pk),
            },
        )
        self.assertEqual(created.status_code, 200)
        self.assertTrue(created.json()['saved_view']['is_shared'])
        self.assertTrue(created.json()['saved_view']['is_default'])
        self.assertEqual(created.json()['saved_view']['team']['id'], self.team.pk)

        self.client.force_login(self.sales)
        visible = self.client.get(
            reverse('console:saved_view_save'),
            {'scope': 'leads'},
        )
        self.assertEqual(visible.status_code, 200)
        self.assertEqual(
            [item['name'] for item in visible.json()['saved_views']],
            ['Primary team queue'],
        )
        self.assertTrue(visible.json()['saved_views'][0]['apply_url'])
        self.assertFalse(visible.json()['saved_views'][0]['is_default'])
        self.assertTrue(visible.json()['saved_views'][0]['is_shared'])
        detail = self.client.get(
            reverse('console:lead_workspace_detail_v2', args=[self.owned_lead.pk])
        )
        shared_context = detail.context['workspace']['saved_views'][0]
        self.assertFalse(shared_context['is_default'])
        self.assertTrue(shared_context['is_shared'])
        self.assertEqual(shared_context['team']['label'], self.team.name)

        self.client.force_login(self.marketing)
        self.assertEqual(
            self.client.get(reverse('console:saved_view_save'), {'scope': 'leads'}).status_code,
            403,
        )

    def test_malicious_saved_filters_are_rejected_or_removed_from_apply_url(self):
        self.client.force_login(self.sales)
        nested = self.client.post(
            reverse('console:saved_view_save'),
            {
                'scope': 'leads',
                'name': 'Nested attack',
                'filters_json': json.dumps({'q': {'$where': 'steal()'}}),
                'columns_json': '[]',
                'sort_json': '[]',
            },
        )
        self.assertEqual(nested.status_code, 400)
        self.assertFalse(SavedView.objects.filter(name='Nested attack').exists())

        normalized = self.client.post(
            reverse('console:saved_view_save'),
            {
                'scope': 'leads',
                'name': 'Unknown keys',
                'filters_json': json.dumps({
                    'stage': 'drop-table',
                    'next': '//attacker.invalid',
                    'owner': '999999999',
                }),
                'columns_json': '[]',
                'sort_json': json.dumps(['not-a-sort']),
            },
        )
        self.assertEqual(normalized.status_code, 200)
        saved_payload = normalized.json()['saved_view']
        self.assertNotIn('attacker.invalid', saved_payload['apply_url'])
        query = parse_qs(urlsplit(saved_payload['apply_url']).query)
        self.assertEqual(query['sort'], ['sla'])
        self.assertNotIn('stage', query)
        self.assertNotIn('owner', query)
        self.assertNotIn('next', query)

    def test_sales_cannot_use_dedicated_assignment_endpoint(self):
        self.client.force_login(self.sales)
        response = self.client.post(
            reverse('console:lead_bulk_assign_v2'),
            {'record_ids': [str(self.owned_lead.pk)], 'assignee_id': str(self.other_sales.pk)},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()['updated'], 0)
        self.owned_lead.refresh_from_db()
        self.assertEqual(self.owned_lead.assignee_id, self.sales.pk)
        self.assertFalse(Activity.objects.filter(submission=self.owned_lead).exists())

    def test_manager_assignment_writes_only_owner_team_activity_and_audit(self):
        self.client.force_login(self.manager)
        original_stage = self.owned_lead.stage
        original_notes = self.owned_lead.follow_up_notes
        response = self.client.post(
            reverse('console:lead_bulk_assign_v2'),
            {
                'record_ids': [str(self.owned_lead.pk), str(self.owned_lead.pk)],
                'assignee_id': str(self.other_sales.pk),
            },
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['updated'], 1)
        self.assertEqual(len(payload['records']), 1)
        self.assertTrue(payload['records'][0]['current_updated_at'])
        self.assertEqual(payload['records'][0]['assignee']['id'], self.other_sales.pk)
        self.assertEqual(payload['records'][0]['team']['id'], self.team.pk)
        self.owned_lead.refresh_from_db()
        self.assertEqual(self.owned_lead.assignee_id, self.other_sales.pk)
        self.assertEqual(self.owned_lead.team_id, self.team.pk)
        self.assertEqual(self.owned_lead.stage, original_stage)
        self.assertEqual(self.owned_lead.follow_up_notes, original_notes)
        activities = Activity.objects.filter(submission=self.owned_lead)
        self.assertEqual(activities.count(), 1)
        activity = activities.get()
        self.assertEqual(activity.activity_type, 'assignment')
        self.assertEqual(activity.direction, 'internal')
        self.assertEqual(activity.body, '')
        audit = AuditLog.objects.get(action='lead_assignment_v2')
        self.assertEqual(audit.entity_id, self.owned_lead.pk)
        self.assertEqual(audit.before_json['assignee_id'], self.sales.pk)
        self.assertEqual(audit.after_json['assignee_id'], self.other_sales.pk)

        retry = self.client.post(
            reverse('console:lead_bulk_assign_v2'),
            {
                'record_ids': [str(self.owned_lead.pk)],
                'assignee_id': str(self.other_sales.pk),
            },
        )
        self.assertEqual(retry.status_code, 200)
        self.assertTrue(retry.json()['ok'])
        self.assertEqual(retry.json()['updated'], 0)
        self.assertFalse(retry.json()['records'][0]['changed'])
        self.assertIn('无需更新', retry.json()['message'])
        self.assertEqual(
            retry.json()['records'][0]['current_updated_at'],
            payload['records'][0]['current_updated_at'],
        )
        self.assertEqual(Activity.objects.filter(submission=self.owned_lead).count(), 1)
        self.assertEqual(AuditLog.objects.filter(action='lead_assignment_v2').count(), 1)

    def test_assignment_scope_hides_missing_and_cross_team_records(self):
        secondary_team = SalesTeam.objects.create(
            site=self.site,
            code='secondary_private',
            name='Secondary private',
            enabled=True,
        )
        secondary_sales = get_user_model().objects.create_user(
            username='secondary-private-sales',
            password='test-password',
        )
        SalesTeamMember.objects.create(
            team=secondary_team,
            user=secondary_sales,
            membership_role='member',
        )
        private_lead = self._lead(full_name='Private team lead', assignee=secondary_sales)
        private_lead.team = secondary_team
        private_lead.save(update_fields=['team'])
        fake_id = private_lead.pk + 100000
        self.client.force_login(self.manager)

        response = self.client.post(
            reverse('console:lead_bulk_assign_v2'),
            {
                'record_ids': [str(private_lead.pk), str(fake_id)],
                'assignee_id': str(self.sales.pk),
            },
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()['updated'], 0)
        self.assertEqual(
            [failure['code'] for failure in response.json()['failures']],
            ['not_found', 'not_found'],
        )
        self.assertEqual(
            response.json()['failures'][0]['message'],
            response.json()['failures'][1]['message'],
        )

    def test_bulk_assignment_returns_real_partial_success(self):
        secondary_team = SalesTeam.objects.create(
            site=self.site,
            code='secondary_partial',
            name='Secondary partial',
            enabled=True,
        )
        secondary_sales = get_user_model().objects.create_user(
            username='secondary-partial-sales',
            password='test-password',
        )
        SalesTeamMember.objects.create(
            team=secondary_team,
            user=secondary_sales,
            membership_role='member',
        )
        private_lead = self._lead(full_name='Partial private lead', assignee=secondary_sales)
        private_lead.team = secondary_team
        private_lead.save(update_fields=['team'])
        self.client.force_login(self.manager)

        response = self.client.post(
            reverse('console:lead_bulk_assign_v2'),
            {
                'record_ids': [str(self.owned_lead.pk), str(private_lead.pk)],
                'assignee_id': str(self.other_sales.pk),
            },
        )
        self.assertEqual(response.status_code, 207)
        payload = response.json()
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['updated'], 1)
        self.assertEqual([record['id'] for record in payload['records']], [self.owned_lead.pk])
        failure = payload['failures'][0]
        self.assertEqual(set(failure), {'id', 'message', 'code'})
        self.assertEqual(failure['id'], private_lead.pk)
        self.assertEqual(failure['code'], 'not_found')
        self.assertTrue(failure['message'])
        self.owned_lead.refresh_from_db()
        private_lead.refresh_from_db()
        self.assertEqual(self.owned_lead.assignee_id, self.other_sales.pk)
        self.assertEqual(private_lead.assignee_id, secondary_sales.pk)

    def test_inactive_owner_cannot_be_new_assignment_target(self):
        inactive = get_user_model().objects.create_user(
            username='inactive-assignment-target',
            password='test-password',
            is_active=False,
        )
        SalesTeamMember.objects.create(team=self.team, user=inactive, membership_role='member')
        self.client.force_login(self.manager)
        response = self.client.post(
            reverse('console:lead_bulk_assign_v2'),
            {'record_ids': [str(self.owned_lead.pk)], 'assignee_id': str(inactive.pk)},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['failures'][0]['code'], 'assignee_unavailable')
        self.owned_lead.refresh_from_db()
        self.assertEqual(self.owned_lead.assignee_id, self.sales.pk)

    def test_pagination_contract_and_active_owner_quick_queue_semantics(self):
        for index in range(26):
            self._lead(full_name=f'Paged Lead {index:02d}', assignee=self.sales)
        self.client.force_login(self.sales)
        response = self.client.get(
            reverse('console:lead_workspace_v2'),
            {'q': 'Paged Lead', 'page_size': '25'},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        pagination = response.context['workspace']['pagination']
        self.assertEqual(pagination['current_page'], 1)
        self.assertEqual(pagination['total_pages'], 2)
        self.assertContains(response, '1 / 2')

        closed = self._lead(full_name='Closed owned lead', assignee=self.sales)
        closed.stage = 'won'
        closed.save(update_fields=['stage'])
        active_queue = self.client.get(
            reverse('console:lead_workspace_v2'),
            {'owner': 'mine', 'sort': 'sla'},
            follow=True,
        )
        self.assertEqual(active_queue.status_code, 200)
        self.assertNotContains(active_queue, 'Closed owned lead')

    def test_detail_get_canonicalizes_updated_sort_when_the_selected_record_moves_pages(self):
        for index in range(20):
            item = self._lead(
                full_name=f'Queue{index:02d} Lead',
                assignee=self.sales,
            )
            LeadSubmission.objects.filter(pk=item.pk).update(
                updated_at=self.now + timedelta(minutes=index),
            )
        LeadSubmission.objects.filter(pk=self.owned_lead.pk).update(
            updated_at=self.now - timedelta(days=1),
        )
        self.client.force_login(self.sales)
        detail_url = reverse(
            'console:lead_workspace_detail_v2',
            args=[self.owned_lead.pk],
        )
        filters = {
            'q': 'Beverage',
            'stage': 'new',
            'language': 'en',
            'source': 'meta_ads',
            'owner': str(self.sales.pk),
            'sla': 'unplanned',
            'sort': 'updated',
            'page': '1',
            'page_size': '20',
            'attacker_key': 'must-not-survive',
        }

        moved_to_second_page = self.client.get(detail_url, filters)
        self.assertEqual(moved_to_second_page.status_code, 302)
        canonical = urlsplit(moved_to_second_page.url)
        canonical_query = parse_qs(canonical.query)
        self.assertEqual(canonical.path, detail_url)
        self.assertEqual(canonical_query['page'], ['2'])
        for key in ('q', 'stage', 'language', 'source', 'owner', 'sla', 'sort', 'page_size'):
            self.assertEqual(canonical_query[key], [filters[key]])
        self.assertNotIn('attacker_key', canonical_query)
        self.assertEqual(self.client.get(moved_to_second_page.url).status_code, 200)

        LeadSubmission.objects.filter(pk=self.owned_lead.pk).update(
            updated_at=self.now + timedelta(days=1),
        )
        moved_back_to_first_page = self.client.get(
            detail_url,
            {**filters, 'page': '2'},
        )
        self.assertEqual(moved_back_to_first_page.status_code, 302)
        self.assertEqual(
            parse_qs(urlsplit(moved_back_to_first_page.url).query)['page'],
            ['1'],
        )
        self.assertEqual(self.client.get(moved_back_to_first_page.url).status_code, 200)

    def test_lead_model_exposes_recoverable_trash_state(self):
        field_names = {field.name for field in LeadSubmission._meta.fields}

        self.assertTrue(
            {
                'trashed_at',
                'trashed_by',
                'trash_reason',
                'restored_at',
                'restored_by',
            }.issubset(field_names)
        )

    def test_trash_and_restore_commands_are_idempotent_and_audited_once(self):
        from leads import lead_workflow_services as workflow

        move = getattr(workflow, 'move_lead_to_trash', None)
        restore = getattr(workflow, 'restore_lead_from_trash', None)
        self.assertTrue(callable(move))
        self.assertTrue(callable(restore))

        moved = move(
            submission_id=self.owned_lead.pk,
            actor=self.manager,
            reason='Duplicate test inquiry',
            clock=lambda: self.now,
        )
        replayed_move = move(
            submission_id=self.owned_lead.pk,
            actor=self.manager,
            reason='Duplicate test inquiry',
            clock=lambda: self.now + timedelta(minutes=1),
        )

        self.assertTrue(moved.changed)
        self.assertFalse(replayed_move.changed)
        self.owned_lead.refresh_from_db()
        self.assertEqual(self.owned_lead.trashed_at, self.now)
        self.assertEqual(self.owned_lead.trashed_by_id, self.manager.pk)
        self.assertEqual(self.owned_lead.trash_reason, 'Duplicate test inquiry')
        self.assertEqual(Activity.objects.filter(
            submission=self.owned_lead,
            activity_type='system',
        ).count(), 1)
        self.assertEqual(AuditLog.objects.filter(
            entity_table='lead_submission',
            entity_id=self.owned_lead.pk,
            action='lead_moved_to_trash',
        ).count(), 1)

        restored = restore(
            submission_id=self.owned_lead.pk,
            actor=self.manager,
            clock=lambda: self.now + timedelta(minutes=2),
        )
        replayed_restore = restore(
            submission_id=self.owned_lead.pk,
            actor=self.manager,
            clock=lambda: self.now + timedelta(minutes=3),
        )

        self.assertTrue(restored.changed)
        self.assertFalse(replayed_restore.changed)
        self.owned_lead.refresh_from_db()
        self.assertIsNone(self.owned_lead.trashed_at)
        self.assertIsNone(self.owned_lead.trashed_by_id)
        self.assertEqual(self.owned_lead.trash_reason, '')
        self.assertEqual(self.owned_lead.restored_at, self.now + timedelta(minutes=2))
        self.assertEqual(self.owned_lead.restored_by_id, self.manager.pk)
        self.assertEqual(AuditLog.objects.filter(
            entity_table='lead_submission',
            entity_id=self.owned_lead.pk,
            action='lead_restored',
        ).count(), 1)

    def test_trash_rejects_converted_and_restore_rejects_privacy_deleted_lead(self):
        from leads import lead_workflow_services as workflow

        move = getattr(workflow, 'move_lead_to_trash', None)
        restore = getattr(workflow, 'restore_lead_from_trash', None)
        self.assertTrue(callable(move))
        self.assertTrue(callable(restore))

        company = Company.objects.create(
            site=self.site,
            owner_user=self.sales,
            team=self.team,
            name='Converted example organization',
        )
        LeadConversion.objects.create(
            submission=self.owned_lead,
            company=company,
            converted_by_user=self.manager,
        )
        with self.assertRaises(ValidationError) as converted_error:
            move(
                submission_id=self.owned_lead.pk,
                actor=self.manager,
                reason='Should be handled in CRM',
                clock=lambda: self.now,
            )
        self.assertEqual(converted_error.exception.code, 'lead_already_converted')
        self.assertIsNone(LeadSubmission.objects.get(pk=self.owned_lead.pk).trashed_at)

        move(
            submission_id=self.other_lead.pk,
            actor=self.manager,
            reason='Candidate cleanup',
            clock=lambda: self.now,
        )
        LeadSubmission.objects.filter(pk=self.other_lead.pk).update(
            config_json={'privacy_deleted': True},
        )
        with self.assertRaises(ValidationError) as privacy_error:
            restore(
                submission_id=self.other_lead.pk,
                actor=self.manager,
                clock=lambda: self.now + timedelta(minutes=1),
            )
        self.assertEqual(privacy_error.exception.code, 'privacy_deleted')
        self.assertIsNotNone(LeadSubmission.objects.get(pk=self.other_lead.pk).trashed_at)

    def test_workspace_hides_trashed_leads_and_manager_can_open_trash_queue(self):
        LeadSubmission.objects.filter(pk=self.owned_lead.pk).update(
            trashed_at=self.now,
            trashed_by=self.manager,
            trash_reason='Duplicate inquiry',
        )
        self.client.force_login(self.manager)

        active_response = self.client.get(
            reverse('console:lead_workspace_v2'),
            {'sort': 'newest'},
            follow=True,
        )
        self.assertEqual(active_response.status_code, 200)
        self.assertNotIn(
            self.owned_lead.pk,
            [row['id'] for row in active_response.context['workspace']['rows']],
        )

        trash_response = self.client.get(
            reverse('console:lead_workspace_v2'),
            {'view': 'trash', 'sort': 'newest'},
            follow=True,
        )
        self.assertEqual(trash_response.status_code, 200)
        trash_workspace = trash_response.context['workspace']
        self.assertEqual(getattr(trash_workspace['filters'], 'view', None), 'trash')
        self.assertEqual(
            [row['id'] for row in trash_workspace['rows']],
            [self.owned_lead.pk],
        )

    def _mark_owned_lead_trashed(self):
        LeadSubmission.objects.filter(pk=self.owned_lead.pk).update(
            trashed_at=self.now, trashed_by=self.manager, trash_reason='Operational isolation test',
        )

    def test_trash_operational_legacy_list_excludes_record_but_preserves_evidence(self):
        from console.leads_workspace import _build_submissions_context

        self._mark_owned_lead_trashed()
        request = RequestFactory().get('/admin/leads/', {'tab': 'submissions'})
        request.user = self.manager
        context = _build_submissions_context(self.site, request, 'en', [])
        self.assertEqual([int(row['id']) for row in context['table']['rows']], [self.other_lead.pk])
        self.assertTrue(LeadSubmission.objects.filter(pk=self.owned_lead.pk).exists())

    def test_trash_operational_sales_queue_excludes_record(self):
        from console.sales_queries import build_workbench_context

        self._mark_owned_lead_trashed()
        context = build_workbench_context(site=self.site, user=self.manager, now=self.now)
        ids = [int(row.entity_id) for row in context['action_queue'] if row.kind == 'lead']
        self.assertEqual(ids, [self.other_lead.pk])

    def test_trash_operational_role_workbench_excludes_record(self):
        from console.workbench_queries import _build_sales_workbench

        self._mark_owned_lead_trashed()
        context = _build_sales_workbench(
            site=self.site, user=self.manager, roles={ROLE_SALES_MANAGER},
            variant='sales_manager', now=self.now, limit=40,
        )
        section = next(row for row in context['sections'] if row['key'] == 'leads')
        self.assertEqual([int(row['id']) for row in section['items']], [self.other_lead.pk])

    def test_trash_operational_task_search_and_target_resolution_reject_record(self):
        from django.http import Http404
        from console.task_views_v2 import _scoped_target

        self._mark_owned_lead_trashed()
        self.client.force_login(self.manager)
        response = self.client.get(reverse('console:task_target_search_v2'), {'type': 'lead', 'q': 'Amina'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['items'], [])
        with self.assertRaises(Http404):
            _scoped_target(site=self.site, user=self.manager, target_type='lead', target_id=self.owned_lead.pk)
        self.assertEqual(
            _scoped_target(site=self.site, user=self.manager, target_type='lead', target_id=self.other_lead.pk)['submission'].pk,
            self.other_lead.pk,
        )

    def test_trash_operational_legacy_editor_and_stage_post_cannot_change_record(self):
        self._mark_owned_lead_trashed()
        self.client.force_login(self.manager)
        response = self.client.get(reverse('console:lead_submission_edit', args=[self.owned_lead.pk]))
        self.assertEqual(response.status_code, 404)
        self.client.post(reverse('console:lead_submission_bulk_stage'), {
            'submission_ids': [str(self.owned_lead.pk)], 'bulk_stage': 'lost',
        })
        self.owned_lead.refresh_from_db()
        self.assertEqual(self.owned_lead.stage, 'new')
        self.assertFalse(AuditLog.objects.filter(
            entity_table='lead_submission', entity_id=self.owned_lead.pk,
            action='lead_bulk_stage_updated',
        ).exists())

    def test_trash_operational_team_counts_exclude_record(self):
        from console.views import sales_team_usage, sales_team_usage_queryset

        self._mark_owned_lead_trashed()
        self.assertEqual(sales_team_usage(self.team)['open_leads'], 1)
        annotated = sales_team_usage_queryset(SalesTeam.objects.filter(pk=self.team.pk)).get()
        self.assertEqual(annotated.open_lead_count, 1)

    @override_settings(NEWCROWN_ALLOW_EXTERNAL_IO=True, NEWCROWN_RUN_SCHEDULED_TASKS=True)
    def test_trash_operational_reminder_command_selects_only_active_records(self):
        from io import StringIO
        from django.test import override_settings
        from leads.management.commands.send_lead_reminders import Command

        self._mark_owned_lead_trashed()
        LeadSubmission.objects.filter(pk__in=[self.owned_lead.pk, self.other_lead.pk]).update(
            submitted_at=self.now - timedelta(days=2), notification_status='failed',
        )
        selected = []
        def fake_send(submission, *, reminder=False):
            selected.append((submission.pk, reminder))
            return False
        with (
            override_settings(SITEOS_LEAD_REMINDER_HOURS=1, SITEOS_LEAD_REMINDER_REPEAT_HOURS=1),
            patch('leads.management.commands.send_lead_reminders.email_delivery_configured', return_value=True),
            patch('leads.management.commands.send_lead_reminders.send_submission_notification', side_effect=fake_send),
        ):
            Command(stdout=StringIO()).handle()
        self.assertEqual(selected, [(self.other_lead.pk, False), (self.other_lead.pk, True)])
        self.owned_lead.refresh_from_db()
        self.assertEqual(self.owned_lead.notification_status, 'failed')
        self.assertIsNone(self.owned_lead.reminder_sent_at)

    def test_trash_operational_stage_service_rechecks_stale_record(self):
        from leads.services import LeadCaptureError, update_submission_stage

        self._mark_owned_lead_trashed()
        with self.assertRaises(LeadCaptureError) as error:
            update_submission_stage(
                submission=self.owned_lead, stage='lost', buyer_value=None, buyer_currency='USD',
            )
        self.assertEqual(error.exception.code, 'lead_trashed')
        self.owned_lead.refresh_from_db()
        self.assertEqual(self.owned_lead.stage, 'new')

    def test_trash_operational_owner_service_rechecks_locked_record(self):
        from leads.lead_workflow_services import assign_lead_owner

        self._mark_owned_lead_trashed()
        with self.assertRaises(ValidationError) as error:
            assign_lead_owner(
                submission_id=self.owned_lead.pk, actor=self.manager, assignee_id=self.other_sales.pk,
            )
        self.assertEqual(error.exception.code, 'lead_trashed')
        self.owned_lead.refresh_from_db()
        self.assertEqual(self.owned_lead.assignee_id, self.sales.pk)

    def test_trash_operational_disposition_service_rejects_locked_record(self):
        from leads.lead_workflow_services import dispose_lead

        self._mark_owned_lead_trashed()
        with self.assertRaises(ValidationError) as error:
            dispose_lead(
                submission_id=self.owned_lead.pk, actor=self.manager,
                expected_updated_at=self.owned_lead.updated_at, stage='lost', qualification={},
                activity={'activity_type': 'note', 'direction': 'internal', 'subject': 'Closed', 'body': 'Test'},
                idempotency_token='trash-direct-disposition',
            )
        self.assertEqual(error.exception.code, 'lead_trashed')
        self.owned_lead.refresh_from_db()
        self.assertEqual(self.owned_lead.stage, 'new')

    def test_trash_operational_conversion_service_rejects_locked_record(self):
        from leads.crm_services import convert_qualified_lead

        self._prepare_conversion(self.owned_lead)
        self._mark_owned_lead_trashed()
        before = self._conversion_counts(self.owned_lead)
        with self.assertRaises(ValidationError) as error:
            convert_qualified_lead(submission_id=self.owned_lead.pk, actor=self.manager)
        self.assertEqual(error.exception.code, 'lead_trashed')
        self.assertEqual(self._conversion_counts(self.owned_lead), before)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', NEWCROWN_ALLOW_EXTERNAL_IO=True)
    def test_trash_operational_notification_rechecks_stale_record_before_smtp(self):
        from leads.notifications import send_submission_notification

        self.form.notify_emails = 'synthetic@example.invalid'
        self.form.save(update_fields=['notify_emails'])
        self._mark_owned_lead_trashed()
        with self.captureOnCommitCallbacks(execute=True):
            self.assertFalse(send_submission_notification(self.owned_lead))
            self.assertFalse(send_submission_notification(self.owned_lead, reminder=True))
        self.assertEqual(len(mail.outbox), 0)
        self.owned_lead.refresh_from_db()
        self.assertEqual(self.owned_lead.notification_status, 'sent')
        self.assertIsNone(self.owned_lead.notified_at)
        self.assertIsNone(self.owned_lead.reminder_sent_at)

    def _delivery_outbox(self, *, stage_key='submitted', status='pending'):
        integration = MarketingIntegration.objects.get(site=self.site, integration_type='pixel')
        return LeadEventOutbox.objects.create(
            submission=self.owned_lead, integration=integration, stage_key=stage_key,
            event_name='Lead', event_id=f'restore-contract-{stage_key}', action_source='website',
            payload_json={'event_id': f'restore-contract-{stage_key}', 'event_name': 'Lead',
                          'event_time': int(timezone.now().timestamp())},
            status=status, attempts=2 if status == 'sent' else 0,
        )

    @override_settings(NEWCROWN_ALLOW_EXTERNAL_IO=True)
    def test_trash_outbox_worker_preserves_pending_and_sent_states(self):
        from leads.services import dispatch_pending_outbox

        pending = self._delivery_outbox()
        sent = self._delivery_outbox(stage_key='contacted', status='sent')
        self._mark_owned_lead_trashed()
        with patch('leads.services.dispatch_meta_outbox_event') as delivery:
            self.assertEqual(dispatch_pending_outbox(submission=self.owned_lead), (0, 0))
            delivery.assert_not_called()
        pending.refresh_from_db()
        sent.refresh_from_db()
        self.assertEqual((pending.status, pending.attempts), ('pending', 0))
        self.assertEqual((sent.status, sent.attempts), ('sent', 2))

    @override_settings(NEWCROWN_ALLOW_EXTERNAL_IO=True)
    def test_trash_outbox_direct_send_rechecks_stale_record(self):
        from leads.services import dispatch_outbox_event

        pending = self._delivery_outbox()
        self._mark_owned_lead_trashed()
        with patch('leads.services.dispatch_meta_outbox_event') as delivery:
            self.assertFalse(dispatch_outbox_event(pending))
            delivery.assert_not_called()
        pending.refresh_from_db()
        self.assertEqual((pending.status, pending.attempts), ('pending', 0))

    @override_settings(NEWCROWN_ALLOW_EXTERNAL_IO=True)
    def test_trash_outbox_claimed_before_trash_returns_to_resumable_queue(self):
        from leads.services import dispatch_claimed_outbox_event

        claimed = self._delivery_outbox(status='sending')
        self._mark_owned_lead_trashed()
        with patch('leads.services.dispatch_meta_outbox_event') as delivery:
            self.assertFalse(dispatch_claimed_outbox_event(claimed))
            delivery.assert_not_called()
        claimed.refresh_from_db()
        self.assertEqual((claimed.status, claimed.attempts), ('pending', 0))

    @override_settings(NEWCROWN_ALLOW_EXTERNAL_IO=True)
    def test_restore_outbox_resumes_original_target_without_replaying_sent(self):
        from io import BytesIO
        from leads.lead_workflow_services import restore_lead_from_trash
        from leads.services import dispatch_pending_outbox

        pending = self._delivery_outbox()
        sent = self._delivery_outbox(stage_key='contacted', status='sent')
        original_payload = pending.payload_json.copy()
        self._mark_owned_lead_trashed()
        restore_lead_from_trash(submission_id=self.owned_lead.pk, actor=self.manager)
        with (
            patch('leads.services.resolve_meta_access_token', return_value='synthetic-only'),
            patch('leads.services.urllib.request.urlopen') as transport,
        ):
            transport.return_value.__enter__.return_value = BytesIO(b'{"events_received":1}')
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(dispatch_pending_outbox(submission=self.owned_lead), (1, 0))
            self.assertEqual(dispatch_pending_outbox(submission=self.owned_lead), (0, 0))
            transport.assert_called_once()
            self.assertIn('/1234567890/events', transport.call_args.args[0].full_url)
        pending.refresh_from_db()
        sent.refresh_from_db()
        self.assertEqual((pending.status, pending.attempts), ('sent', 1))
        self.assertEqual(pending.payload_json, original_payload)
        self.assertEqual((sent.status, sent.attempts), ('sent', 2))

    @override_settings(NEWCROWN_ALLOW_EXTERNAL_IO=True)
    def test_trash_manual_retry_rejects_then_restore_reenables_original_retry(self):
        from console.marketing_queries import outbox_retry_contract, retryable_outbox_q
        from leads.lead_workflow_services import restore_lead_from_trash

        failed = self._delivery_outbox(status='failed')
        self._mark_owned_lead_trashed()
        failed.refresh_from_db()
        retryable, reason = outbox_retry_contract(failed)
        self.assertFalse(retryable)
        self.assertIn('回收', reason)
        self.assertFalse(LeadEventOutbox.objects.filter(retryable_outbox_q(), pk=failed.pk).exists())
        self.client.force_login(self.admin)
        url = reverse('console:marketing_outbox_retry', args=[failed.pk])
        with patch('console.marketing_views.dispatch_claimed_outbox_event') as delivery:
            response = self.client.post(url)
            self.assertEqual(response.status_code, 409)
            delivery.assert_not_called()
        failed.refresh_from_db()
        self.assertEqual((failed.status, failed.attempts), ('failed', 0))
        restore_lead_from_trash(submission_id=self.owned_lead.pk, actor=self.manager)
        failed.refresh_from_db()
        self.assertTrue(outbox_retry_contract(failed)[0])
        self.assertTrue(LeadEventOutbox.objects.filter(retryable_outbox_q(), pk=failed.pk).exists())

    @override_settings(NEWCROWN_ALLOW_EXTERNAL_IO=True)
    def test_restore_does_not_override_revoked_delivery_qualification(self):
        from leads.lead_workflow_services import restore_lead_from_trash
        from leads.services import dispatch_pending_outbox

        pending = self._delivery_outbox()
        self._mark_owned_lead_trashed()
        LeadSubmission.objects.filter(pk=self.owned_lead.pk).update(consent_json={'marketing': False})
        restore_lead_from_trash(submission_id=self.owned_lead.pk, actor=self.manager)
        with patch('leads.services.dispatch_meta_outbox_event') as delivery:
            self.assertEqual(dispatch_pending_outbox(submission=self.owned_lead), (1, 0))
            delivery.assert_not_called()
        pending.refresh_from_db()
        self.assertEqual(pending.status, 'skipped')

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', NEWCROWN_ALLOW_EXTERNAL_IO=True)
    def test_restore_notification_resumes_failed_only_without_replaying_success(self):
        from leads.lead_workflow_services import restore_lead_from_trash
        from leads.notifications import send_submission_notification

        self.form.notify_emails = 'synthetic@example.invalid'
        self.form.save(update_fields=['notify_emails'])
        LeadSubmission.objects.filter(pk=self.owned_lead.pk).update(notification_status='failed')
        self._mark_owned_lead_trashed()
        restore_lead_from_trash(submission_id=self.owned_lead.pk, actor=self.manager)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertFalse(send_submission_notification(self.owned_lead))
            self.assertFalse(send_submission_notification(self.owned_lead))
        self.assertEqual(len(mail.outbox), 1)
        self.owned_lead.refresh_from_db()
        self.assertEqual(self.owned_lead.notification_status, 'sent')
        self.assertIsNotNone(self.owned_lead.notified_at)

    def test_sales_cannot_open_or_mutate_trash_queue(self):
        from console import lead_views_v2 as views

        self.assertTrue(callable(getattr(views, 'lead_bulk_trash_v2', None)))
        self.assertTrue(callable(getattr(views, 'lead_bulk_restore_v2', None)))
        self.client.force_login(self.sales)

        queue_response = self.client.get(
            reverse('console:lead_workspace_v2'),
            {'view': 'trash', 'sort': 'newest'},
        )
        trash_response = self.client.post(
            reverse('console:lead_bulk_trash_v2'),
            {'record_ids': [str(self.owned_lead.pk)]},
        )
        restore_response = self.client.post(
            reverse('console:lead_bulk_restore_v2'),
            {'record_ids': [str(self.owned_lead.pk)]},
        )

        self.assertEqual(queue_response.status_code, 403)
        self.assertEqual(trash_response.status_code, 403)
        self.assertEqual(restore_response.status_code, 403)
        self.owned_lead.refresh_from_db()
        self.assertIsNone(self.owned_lead.trashed_at)

    def test_bulk_trash_returns_partial_success_and_bulk_restore_is_idempotent(self):
        from console import lead_views_v2 as views

        self.assertTrue(callable(getattr(views, 'lead_bulk_trash_v2', None)))
        self.assertTrue(callable(getattr(views, 'lead_bulk_restore_v2', None)))
        secondary_team = SalesTeam.objects.create(
            site=self.site,
            code='secondary_trash',
            name='Secondary trash',
            enabled=True,
        )
        secondary_sales = get_user_model().objects.create_user(
            username='secondary-trash-sales',
            password='test-password',
        )
        SalesTeamMember.objects.create(
            team=secondary_team,
            user=secondary_sales,
            membership_role='member',
        )
        private_lead = self._lead(full_name='Private trash lead', assignee=secondary_sales)
        private_lead.team = secondary_team
        private_lead.save(update_fields=['team'])
        self.client.force_login(self.manager)

        trash_response = self.client.post(
            reverse('console:lead_bulk_trash_v2'),
            {
                'record_ids': [str(self.owned_lead.pk), str(private_lead.pk)],
                'reason': 'Duplicate test inquiry',
            },
        )
        self.assertEqual(trash_response.status_code, 207)
        trash_payload = trash_response.json()
        self.assertEqual(trash_payload['updated'], 1)
        self.assertEqual(
            [record['id'] for record in trash_payload['records']],
            [self.owned_lead.pk],
        )
        self.assertEqual(trash_payload['failures'][0]['code'], 'not_found')
        self.owned_lead.refresh_from_db()
        private_lead.refresh_from_db()
        self.assertIsNotNone(self.owned_lead.trashed_at)
        self.assertIsNone(private_lead.trashed_at)

        restore_response = self.client.post(
            reverse('console:lead_bulk_restore_v2'),
            {'record_ids': [str(self.owned_lead.pk)]},
        )
        replayed_restore = self.client.post(
            reverse('console:lead_bulk_restore_v2'),
            {'record_ids': [str(self.owned_lead.pk)]},
        )
        self.assertEqual(restore_response.status_code, 200)
        self.assertEqual(restore_response.json()['updated'], 1)
        self.assertEqual(replayed_restore.status_code, 200)
        self.assertEqual(replayed_restore.json()['updated'], 0)
        self.owned_lead.refresh_from_db()
        self.assertIsNone(self.owned_lead.trashed_at)
        self.assertEqual(AuditLog.objects.filter(
            entity_table='lead_submission',
            entity_id=self.owned_lead.pk,
            action='lead_restored',
        ).count(), 1)

    def test_legacy_export_payload_and_sales_summary_hide_trashed_leads(self):
        from console.lead_exports import lead_export_queryset
        from console.leads_payload import leads_payload

        LeadSubmission.objects.filter(pk=self.owned_lead.pk).update(
            trashed_at=self.now,
            trashed_by=self.manager,
            trash_reason='Duplicate inquiry',
        )
        request = RequestFactory().get('/admin/leads/submissions/export.csv')
        request.user = self.manager

        export_ids = list(
            lead_export_queryset(request, self.site).values_list('id', flat=True)
        )
        payload = leads_payload('en')
        payload_row_ids = {
            row['id'] for row in payload['views']['submissions']['table']['rows']
        }
        payload_total = next(
            item['value']
            for item in payload['views']['submissions']['summary']
            if item['label'] == '线索总数'
        )
        self.assertEqual(export_ids, [self.other_lead.pk])
        self.assertNotIn(f'lead-{self.owned_lead.pk}', payload_row_ids)
        self.assertEqual(payload_total, 1)

    def test_trashed_lead_cannot_be_reassigned_through_active_bulk_endpoint(self):
        LeadSubmission.objects.filter(pk=self.owned_lead.pk).update(
            trashed_at=self.now,
            trashed_by=self.manager,
            trash_reason='Duplicate inquiry',
        )
        self.client.force_login(self.manager)

        response = self.client.post(
            reverse('console:lead_bulk_assign_v2'),
            {
                'record_ids': [str(self.owned_lead.pk)],
                'assignee_id': str(self.other_sales.pk),
            },
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()['failures'][0]['code'], 'not_found')
        self.owned_lead.refresh_from_db()
        self.assertEqual(self.owned_lead.assignee_id, self.sales.pk)

    def test_bulk_assignment_rechecks_trash_state_after_row_lock(self):
        from leads.lead_workflow_services import assign_lead_owner as real_assign

        self.client.force_login(self.manager)

        def trash_before_lock(**kwargs):
            LeadSubmission.objects.filter(pk=kwargs['submission_id']).update(
                trashed_at=self.now,
                trashed_by=self.manager,
                trash_reason='Concurrent cleanup',
            )
            return real_assign(**kwargs)

        with patch(
            'console.lead_views_v2.assign_lead_owner',
            side_effect=trash_before_lock,
        ):
            response = self.client.post(
                reverse('console:lead_bulk_assign_v2'),
                {
                    'record_ids': [str(self.owned_lead.pk)],
                    'assignee_id': str(self.other_sales.pk),
                },
            )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()['failures'][0]['code'], 'not_found')
        self.owned_lead.refresh_from_db()
        self.assertEqual(self.owned_lead.assignee_id, self.sales.pk)
        # This hook writes on the request connection, inside its new item
        # transaction, so rejection rolls that synthetic write back as well.
        # A separately committed trash update is covered on real PostgreSQL by
        # BatchCommitAuthorizationTests; it must survive the rejected assignment.
        self.assertIsNone(self.owned_lead.trashed_at)

    def test_lead_workspace_renders_one_bulk_selector_for_trash_and_restore(self):
        self.client.force_login(self.manager)
        active_response = self.client.get(
            reverse('console:lead_workspace_v2'),
            {'sort': 'newest'},
            follow=True,
        )
        active_html = active_response.content.decode('utf-8')

        self.assertIn(
            f'data-nc-bulk-trash-url="{reverse("console:lead_bulk_trash_v2")}"',
            active_html,
        )
        self.assertIn(
            f'data-nc-bulk-restore-url="{reverse("console:lead_bulk_restore_v2")}"',
            active_html,
        )
        self.assertIn('href="/admin/sales/leads/?view=trash&amp;sort=newest"', active_html)
        self.assertIn('data-nc-bulk-trash', active_html)
        self.assertIn('data-nc-select-filtered', active_html)
        self.assertIn('选择全部筛选结果', active_html)
        self.assertIn('id="lead-filtered-record-ids"', active_html)
        self.assertIn('id="lead-trash-confirm-modal"', active_html)
        self.assertEqual(active_html.count('data-nc-select-page'), 1)

        LeadSubmission.objects.filter(pk=self.owned_lead.pk).update(
            trashed_at=self.now,
            trashed_by=self.manager,
            trash_reason='Duplicate inquiry',
        )
        trash_response = self.client.get(
            reverse('console:lead_workspace_v2'),
            {'view': 'trash', 'sort': 'newest'},
            follow=True,
        )
        trash_html = trash_response.content.decode('utf-8')
        self.assertIn('data-nc-bulk-restore', trash_html)
        self.assertNotIn('data-nc-bulk-assign disabled', trash_html)
        self.assertEqual(trash_html.count('data-nc-select-page'), 1)

        script = (
            Path(__file__).parent / 'static' / 'console' / 'v2' / 'leads.js'
        ).read_text(encoding='utf-8')
        self.assertIn('postTrashTransition', script)
        self.assertIn('data-nc-bulk-trash', script)
        self.assertIn('data-nc-bulk-restore', script)
        self.assertIn('allFilteredIds', script)
        self.assertIn('data-nc-select-filtered', script)

    def test_detail_get_canonicalizes_sla_sort_after_follow_up_deadline_changes(self):
        for index in range(20):
            item = self._lead(
                full_name=f'SlaQueue{index:02d} Lead',
                assignee=self.sales,
            )
            LeadSubmission.objects.filter(pk=item.pk).update(
                next_follow_up_at=self.now + timedelta(days=2, hours=index),
            )
        LeadSubmission.objects.filter(pk=self.owned_lead.pk).update(
            next_follow_up_at=self.now + timedelta(days=100),
        )
        self.client.force_login(self.sales)
        detail_url = reverse(
            'console:lead_workspace_detail_v2',
            args=[self.owned_lead.pk],
        )

        moved_to_second_page = self.client.get(
            detail_url,
            {'sort': 'sla', 'page': '1', 'page_size': '20'},
        )
        self.assertEqual(moved_to_second_page.status_code, 302)
        self.assertEqual(
            parse_qs(urlsplit(moved_to_second_page.url).query)['page'],
            ['2'],
        )
        self.assertEqual(self.client.get(moved_to_second_page.url).status_code, 200)

        LeadSubmission.objects.filter(pk=self.owned_lead.pk).update(
            next_follow_up_at=self.now - timedelta(hours=1),
        )
        moved_back_to_first_page = self.client.get(
            detail_url,
            {'sort': 'sla', 'page': '2', 'page_size': '20'},
        )
        self.assertEqual(moved_back_to_first_page.status_code, 302)
        self.assertEqual(
            parse_qs(urlsplit(moved_back_to_first_page.url).query)['page'],
            ['1'],
        )
        self.assertEqual(self.client.get(moved_back_to_first_page.url).status_code, 200)
