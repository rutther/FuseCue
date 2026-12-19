"""Archiving a CRM file commits its state, activity and audit together."""
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test import Client, TestCase, override_settings

from console.access import GROUP_BY_ROLE, ROLE_SYSTEM_ADMIN
from console.models import AuditLog
from leads.models import Activity, Company, CrmAttachment
from sitecore.models import Site, SiteLocale


@skipUnless(connection.vendor == 'postgresql', 'Requires actual SQL attachment/activity/audit rollback')
@override_settings(DEBUG=False, ALLOWED_HOSTS=['testserver'], SECURE_SSL_REDIRECT=False)
class AttachmentArchiveAtomicityTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(code='siteos_demo', name='Synthetic archive', default_locale='en')
        SiteLocale.objects.create(site=self.site, locale_code='en', label='English', enabled=True, is_default=True)
        self.user = get_user_model().objects.create_user(username='archive-admin', password='synthetic-only')
        self.user.groups.add(Group.objects.get_or_create(name=GROUP_BY_ROLE[ROLE_SYSTEM_ADMIN])[0])
        self.company = Company.objects.create(site=self.site, name='Synthetic archive target', normalized_name='synthetic archive target')
        self.row = CrmAttachment.objects.create(site=self.site, company=self.company, title='Synthetic file',
            storage_path='synthetic/owned.txt', status='active')
        self.url = f'/admin/api/sales/attachments/{self.row.pk}/archive/'
        self.client = Client(raise_request_exception=False)
        self.client.force_login(self.user)

    def test_activity_failure_keeps_file_active_without_partial_history(self):
        with patch('console.sales_views.append_activity', side_effect=RuntimeError('Synthetic activity failure')):
            response = self.client.post(self.url)
        self.assertEqual(response.status_code, 500)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, 'active')
        self.assertEqual(Activity.objects.filter(company=self.company).count(), 0)
        self.assertEqual(AuditLog.objects.filter(action='crm_attachment_archived', entity_id=self.row.pk).count(), 0)

    def test_audit_failure_rolls_back_file_and_real_created_activity(self):
        with patch('console.sales_views.record_audit', side_effect=RuntimeError('Synthetic audit failure')):
            response = self.client.post(self.url)
        self.assertEqual(response.status_code, 500)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, 'active')
        self.assertEqual(Activity.objects.filter(company=self.company).count(), 0)
        self.assertEqual(AuditLog.objects.filter(action='crm_attachment_archived', entity_id=self.row.pk).count(), 0)

    def test_success_and_repeat_have_one_archived_state_and_one_history(self):
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, 200)
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, 'archived')
        self.assertEqual(Activity.objects.filter(company=self.company, activity_type='file').count(), 1)
        self.assertEqual(AuditLog.objects.filter(action='crm_attachment_archived', entity_id=self.row.pk).count(), 1)
        self.assertEqual(self.client.post(self.url).status_code, 404)
        self.assertEqual(Activity.objects.filter(company=self.company).count(), 1)
        self.assertEqual(AuditLog.objects.filter(action='crm_attachment_archived', entity_id=self.row.pk).count(), 1)

    def test_other_site_and_unowned_target_cannot_be_archived(self):
        other_site = Site.objects.create(code='archive_other', name='Synthetic other site')
        foreign_company = Company.objects.create(site=other_site, name='Other site', normalized_name='other site')
        foreign = CrmAttachment.objects.create(site=other_site, company=foreign_company, title='Other site',
            storage_path='synthetic/other.txt', status='active')
        self.assertEqual(self.client.post(f'/admin/api/sales/attachments/{foreign.pk}/archive/').status_code, 404)
        foreign.refresh_from_db()
        self.assertEqual(foreign.status, 'active')
        outsider = get_user_model().objects.create_user(username='archive-outsider', password='synthetic-only')
        self.client.force_login(outsider)
        self.assertIn(self.client.post(self.url).status_code, (403, 404))
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, 'active')
        self.assertEqual(Activity.objects.filter(company=self.company).count(), 0)
