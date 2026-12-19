"""Retained UI writes through real routing, CSRF, permissions and full SQL.

These are existing-contract regressions, not new business rules. A missing
write, scope gate, version check, audit rollback or replay guard must fail the
corresponding assertion. No customer-pool, export or WhatsApp workflows run.
"""
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from console.access import GROUP_BY_ROLE, ROLE_CONTENT_OPS, ROLE_MARKETING_OPS, ROLE_SALES
from console.content_access import ASSETS_READ, ASSETS_WRITE
from console.lead_forms import lead_form_version_token
from console.models import AuditLog, ContentAccessGrant
from leads.models import (Activity, CrmAttachment, CrmMutationReceipt,
                          LeadFormDefinition, LeadSubmission, PrivacyRequest,
                          SalesTeam, SalesTeamMember)
from sitecore.models import MediaAsset, Site, SiteLocale, ThreeDPlacement, ThreeDViewProfile


@skipUnless(connection.vendor == 'postgresql', 'Requires authoritative full-SQL write contracts')
@override_settings(DEBUG=False, ALLOWED_HOSTS=['testserver'], SECURE_SSL_REDIRECT=False)
class RetainedHttpWriteTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(code='siteos_demo', name='Synthetic HTTP', default_locale='en')
        self.locale = SiteLocale.objects.create(site=self.site, locale_code='en', label='English',
                                               enabled=True, is_default=True)
        self.other_site = Site.objects.create(code='http_other', name='Synthetic other')
        self.other_locale = SiteLocale.objects.create(site=self.other_site, locale_code='en',
                                                     label='English', enabled=True, is_default=True)
        User = get_user_model()
        self.admin = User.objects.create_superuser('http-admin', 'admin@example.invalid', 'synthetic-only')
        self.sales = User.objects.create_user('http-sales', password='synthetic-only')
        self.marketing = User.objects.create_user('http-marketing', password='synthetic-only')
        self.peer = User.objects.create_user('http-peer', password='synthetic-only')
        for actor, role in ((self.sales, ROLE_SALES), (self.peer, ROLE_SALES),
                            (self.marketing, ROLE_MARKETING_OPS)):
            actor.groups.add(Group.objects.get_or_create(name=GROUP_BY_ROLE[role])[0])
        self.team = SalesTeam.objects.create(site=self.site, code='http_team', name='Synthetic HTTP')
        self.peer_team = SalesTeam.objects.create(site=self.site, code='http_peer', name='Synthetic peer')
        SalesTeamMember.objects.create(team=self.team, user=self.sales, membership_role='member')
        SalesTeamMember.objects.create(team=self.peer_team, user=self.peer, membership_role='member')
        self.form = self.make_form(self.site, self.locale, 'http_form')
        self.foreign_form = self.make_form(self.other_site, self.other_locale, 'http_foreign')
        self.lead = LeadSubmission.objects.create(site=self.site, locale=self.locale, form=self.form,
            team=self.team, assignee=self.sales, full_name='Synthetic HTTP lead',
            email='http-lead@example.invalid', stage='new', source_channel='website',
            submitted_at=timezone.now(), stage_updated_at=timezone.now())
        self.foreign_lead = LeadSubmission.objects.create(site=self.other_site, locale=self.other_locale,
            form=self.foreign_form, full_name='Synthetic foreign lead', stage='new',
            submitted_at=timezone.now(), stage_updated_at=timezone.now())
        self.clients = {}

    @staticmethod
    def make_form(site, locale, code):
        return LeadFormDefinition.objects.create(site=site, locale=locale, code=code,
            name='Synthetic form', category='project', channel='website', scope_type='site',
            scope_value='*', status='active', capi_enabled=False, form_schema={}, config_json={})

    def client_for(self, actor):
        if actor.pk not in self.clients:
            client = Client(enforce_csrf_checks=True, raise_request_exception=False)
            # Obtain a real form cookie before authentication; force_login does
            # not turn CSRF checks off. All mutations below use this same client.
            self.assertEqual(client.get('/admin/login/').status_code, 200)
            self.assertIn('csrftoken', client.cookies)
            client.force_login(actor)
            self.clients[actor.pk] = client
        return self.clients[actor.pk]

    def post(self, actor, route, data, args=(), *, csrf=True):
        client = self.client_for(actor)
        headers = {'HTTP_X_CSRFTOKEN': client.cookies['csrftoken'].value} if csrf else {}
        return client.post(reverse('console:' + route, args=args), data, **headers)

    def form_data(self, code='http_new', name='Synthetic saved form', version=''):
        return dict(code=code, name=name, category='project', locale=str(self.locale.pk),
            channel='website', scope_type='site', scope_value='*', status='active',
            submission_event_name='Lead', contacted_event_name='contacted_lead',
            qualified_event_name='qualified_lead', won_event_name='converted',
            config_json='{}', version=version, field_full_name_enabled='on', field_email_enabled='on')

    def activity_data(self):
        return dict(target_type='lead', target_id=str(self.lead.pk), activity_type='note',
            direction='internal', subject='Synthetic retained note', body='No external delivery.',
            occurred_at='2026-10-15T10:00', idempotency_token='retained-http-note-0001')

    def test_activity_saves_once_and_replay_reuses_the_same_history(self):
        data = self.activity_data()
        first = self.post(self.sales, 'activity_create', data)
        self.assertEqual(first.status_code, 200)
        replay = self.post(self.sales, 'activity_create', data)
        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay.json()['replayed'])
        self.assertEqual(first.json()['activity_id'], replay.json()['activity_id'])
        row = Activity.objects.get(submission=self.lead, subject='Synthetic retained note')
        self.assertEqual(row.body, 'No external delivery.')
        self.assertEqual(row.actor_user_id, self.sales.pk)
        self.assertEqual(CrmMutationReceipt.objects.filter(mutation_scope='activity.create').count(), 1)
        self.assertEqual(AuditLog.objects.filter(action='crm_activity_created', entity_id=row.pk).count(), 1)

    def test_activity_denies_missing_csrf_wrong_role_and_unowned_or_foreign_lead(self):
        data = self.activity_data()
        self.assertEqual(self.post(self.sales, 'activity_create', data, csrf=False).status_code, 403)
        self.assertEqual(self.post(self.marketing, 'activity_create', data).status_code, 403)
        self.assertEqual(self.post(self.peer, 'activity_create', data).status_code, 404)
        self.assertEqual(self.post(self.sales, 'activity_create',
            {**data, 'target_id': self.foreign_lead.pk}).status_code, 404)
        self.assertEqual(Activity.objects.count(), 0)
        self.assertEqual(CrmMutationReceipt.objects.count(), 0)

    def test_activity_audit_failure_rolls_back_note_and_replay_receipt(self):
        with patch('console.audit.record_audit',
                   side_effect=RuntimeError('Synthetic audit unavailable')):
            response = self.post(self.sales, 'activity_create', self.activity_data())
        self.assertEqual(response.status_code, 500)
        self.assertEqual(Activity.objects.count(), 0)
        self.assertEqual(CrmMutationReceipt.objects.count(), 0)

    def test_attachment_upload_persists_private_bytes_history_and_scoped_download(self):
        with TemporaryDirectory(prefix='retained-http-private-') as directory:
            root = Path(directory)
            with patch.dict('os.environ', {'SITEOS_CRM_ATTACHMENT_STORAGE_ROOT': str(root)}):
                data = dict(target_type='lead', target_id=self.lead.pk, title='Synthetic file',
                    file=SimpleUploadedFile('note.txt', b'synthetic retained bytes', content_type='text/plain'))
                response = self.post(self.sales, 'crm_attachments', data)
                self.assertEqual(response.status_code, 201)
                row = CrmAttachment.objects.get(pk=response.json()['attachment']['id'])
                self.assertEqual(row.submission_id, self.lead.pk)
                self.assertEqual(row.uploaded_by_user_id, self.sales.pk)
                self.assertEqual((root / row.storage_path).read_bytes(), b'synthetic retained bytes')
                self.assertEqual(row.sha256, hashlib.sha256(b'synthetic retained bytes').hexdigest())
                self.assertEqual(row.file_size_bytes, 24)
                self.assertEqual(Activity.objects.filter(submission=self.lead, activity_type='file').count(), 1)
                self.assertEqual(AuditLog.objects.filter(action='crm_attachment_uploaded', entity_id=row.pk).count(), 1)
                url = reverse('console:crm_attachment_download', args=[row.pk])
                download = self.client_for(self.sales).get(url)
                self.assertEqual(download.status_code, 200)
                # Django Client's closing iterator closes the response while
                # keeping request_finished from closing TestCase's transaction.
                self.assertEqual(b''.join(download.streaming_content), b'synthetic retained bytes')
                directives = {part.strip() for part in download['Cache-Control'].split(',')}
                self.assertTrue({'private', 'no-store'}.issubset(directives))
                self.assertEqual(self.client_for(self.peer).get(url).status_code, 404)

    def test_attachment_denials_do_not_create_rows_or_private_files(self):
        with TemporaryDirectory(prefix='retained-http-denied-') as directory:
            with patch.dict('os.environ', {'SITEOS_CRM_ATTACHMENT_STORAGE_ROOT': directory}):
                for actor, target, filename, expected in (
                    (self.peer, self.lead, 'no.txt', 404),
                    (self.sales, self.foreign_lead, 'no.txt', 404),
                    (self.marketing, self.lead, 'no.txt', 403),
                    (self.sales, self.lead, 'no.exe', 400),
                ):
                    with self.subTest(actor=actor.username, target=target.pk, filename=filename):
                        response = self.post(actor, 'crm_attachments', dict(target_type='lead',
                            target_id=target.pk, file=SimpleUploadedFile(filename, b'denied')))
                        self.assertEqual(response.status_code, expected)
                self.assertEqual(CrmAttachment.objects.count(), 0)
                self.assertEqual(Activity.objects.count(), 0)
                self.assertEqual(list(Path(directory).rglob('*')), [])

    def test_attachment_database_failure_leaves_no_blob_or_upload_record(self):
        with TemporaryDirectory(prefix='retained-http-failed-upload-') as directory:
            with patch.dict('os.environ', {'SITEOS_CRM_ATTACHMENT_STORAGE_ROOT': directory}):
                with patch('console.crm_files.CrmAttachment.objects.create',
                           side_effect=RuntimeError('Synthetic database unavailable')):
                    response = self.post(self.sales, 'crm_attachments', dict(target_type='lead',
                        target_id=self.lead.pk, file=SimpleUploadedFile('failed.txt', b'synthetic failure')))
                self.assertEqual(response.status_code, 500)
                self.assertEqual(CrmAttachment.objects.count(), 0)
                self.assertEqual(Activity.objects.count(), 0)
                self.assertFalse(any(path.is_file() for path in Path(directory).rglob('*')))

    def test_all_retained_newly_covered_routes_reject_missing_csrf_before_mutation(self):
        cases = (
            ('activity_create', self.sales, self.activity_data(), ()),
            ('crm_attachments', self.sales, dict(target_type='lead', target_id=self.lead.pk), ()),
            ('marketing_form_create', self.marketing, self.form_data(), ()),
            ('lead_form_create', self.marketing, self.form_data(), ()),
            ('lead_form_edit', self.marketing, self.form_data(), (self.form.pk,)),
            ('lead_submission_edit', self.sales, dict(stage='contacted'), (self.lead.pk,)),
            ('article_locale_create', self.admin, dict(source_locale='en', target_locale='fr'), ()),
            ('privacy_request_register', self.marketing, dict(request_type='restrict',
                requester_email='csrf@example.invalid'), ()),
            ('system_team_create', self.admin, dict(site=self.site.pk, code='csrf_new', name='Denied'), ()),
        )
        for route, actor, data, args in cases:
            with self.subTest(route=route):
                self.assertEqual(self.post(actor, route, data, args, csrf=False).status_code, 403)
        self.lead.refresh_from_db()
        self.assertEqual(self.lead.stage, 'new')
        self.assertEqual(LeadFormDefinition.objects.count(), 2)
        self.assertEqual(SalesTeam.objects.count(), 2)
        self.assertEqual(SiteLocale.objects.count(), 2)
        self.assertEqual((Activity.objects.count(), CrmAttachment.objects.count(),
                          PrivacyRequest.objects.count(), AuditLog.objects.count()), (0, 0, 0, 0))

    def test_both_form_creation_aliases_save_and_deny_sales(self):
        for route, code in (('marketing_form_create', 'http_marketing_new'),
                            ('lead_form_create', 'http_legacy_new')):
            with self.subTest(route=route):
                data = self.form_data(code=code)
                self.assertEqual(self.post(self.sales, route, data).status_code, 403)
                self.assertFalse(LeadFormDefinition.objects.filter(site=self.site, code=code).exists())
                self.assertEqual(self.post(self.marketing, route, data).status_code, 302)
                row = LeadFormDefinition.objects.get(site=self.site, code=code)
                self.assertEqual(row.name, 'Synthetic saved form')
                self.assertEqual(row.locale_id, self.locale.pk)
                self.assertFalse(row.capi_enabled)
                self.assertEqual(AuditLog.objects.filter(action='lead_form_created', entity_id=row.pk).count(), 1)

    def test_form_edit_rejects_other_site_and_stale_version_without_overwriting(self):
        token = lead_form_version_token(self.form)
        args = [self.form.pk]
        data = self.form_data(code=self.form.code, name='Synthetic revised', version=token)
        self.assertEqual(self.post(self.sales, 'lead_form_edit', data, args).status_code, 403)
        self.assertEqual(self.post(self.marketing, 'lead_form_edit', data, [self.foreign_form.pk]).status_code, 404)
        self.assertEqual(self.post(self.marketing, 'lead_form_edit', data, args).status_code, 302)
        stale = self.post(self.marketing, 'lead_form_edit', {**data, 'name': 'Must not overwrite'}, args)
        self.assertEqual(stale.status_code, 200)
        self.assertTrue(stale.context['lead_form_editor'].non_field_errors())
        self.form.refresh_from_db()
        self.foreign_form.refresh_from_db()
        self.assertEqual(self.form.name, 'Synthetic revised')
        self.assertEqual(self.foreign_form.name, 'Synthetic form')
        self.assertEqual(AuditLog.objects.filter(action='lead_form_updated', entity_id=self.form.pk).count(), 1)

    def test_lead_edit_saves_followup_and_rejects_wrong_role_or_scope(self):
        data = dict(stage='contacted', assignee=self.sales.pk, source_channel='website',
            source_detail='Synthetic source', follow_up_notes='Synthetic note',
            follow_up_entry='Synthetic first contact', buyer_currency='USD')
        for actor, row, expected in ((self.marketing, self.lead, 403),
                                    (self.peer, self.lead, 404),
                                    (self.sales, self.foreign_lead, 404)):
            self.assertEqual(self.post(actor, 'lead_submission_edit', data, [row.pk]).status_code, expected)
        self.lead.refresh_from_db()
        self.assertEqual(self.lead.stage, 'new')
        self.assertEqual(self.post(self.sales, 'lead_submission_edit', data, [self.lead.pk]).status_code, 302)
        self.lead.refresh_from_db()
        self.assertEqual(self.lead.stage, 'contacted')
        self.assertEqual(self.lead.follow_up_notes, 'Synthetic note')
        self.assertEqual(self.lead.config_json['follow_up_history'][0]['note'], 'Synthetic first contact')
        self.assertEqual(AuditLog.objects.filter(action='lead_updated', entity_id=self.lead.pk).count(), 1)

    def test_locale_creation_requires_content_authority_and_keeps_existing_scope(self):
        data = {'source_locale': 'en', 'target_locale': 'fr'}
        self.assertEqual(self.post(self.sales, 'article_locale_create', data).status_code, 403)
        self.assertFalse(SiteLocale.objects.filter(site=self.site, locale_code='fr').exists())
        self.assertEqual(self.post(self.admin, 'article_locale_create', data).status_code, 302)
        created = SiteLocale.objects.get(site=self.site, locale_code='fr')
        self.assertTrue(created.enabled)
        self.assertFalse(created.is_default)
        self.assertFalse(SiteLocale.objects.filter(site=self.other_site, locale_code='fr').exists())
        self.assertEqual(self.post(self.admin, 'article_locale_create', data).status_code, 200)
        self.assertEqual(SiteLocale.objects.filter(site=self.site, locale_code='fr').count(), 1)

    def test_privacy_registration_reuses_active_request_without_executing_it(self):
        data = dict(request_type='restrict', requester_email='http-lead@example.invalid',
                    requester_name='Synthetic requester', submission_id=self.lead.pk)
        self.assertEqual(self.post(self.sales, 'privacy_request_register', data).status_code, 403)
        foreign = self.post(self.marketing, 'privacy_request_register',
                            {**data, 'submission_id': self.foreign_lead.pk})
        self.assertEqual(foreign.status_code, 200)
        self.assertEqual(PrivacyRequest.objects.count(), 0)
        first = self.post(self.marketing, 'privacy_request_register', data)
        repeat = self.post(self.marketing, 'privacy_request_register', data)
        self.assertEqual(first.status_code, 302)
        self.assertEqual(repeat.status_code, 302)
        self.assertEqual(first['Location'], repeat['Location'])
        row = PrivacyRequest.objects.get(site=self.site)
        self.assertEqual(row.request_type, 'restrict')
        self.assertEqual(row.submission_id, self.lead.pk)
        self.assertEqual(row.status, 'pending')
        self.assertEqual(AuditLog.objects.filter(action='privacy_request_created', entity_id=row.pk).count(), 1)
        self.lead.refresh_from_db()
        self.assertEqual(self.lead.stage, 'new')

    def test_team_creation_requires_admin_and_duplicate_never_replaces_team(self):
        data = dict(site=self.site.pk, code='http_created', name='Synthetic created team', enabled='on')
        self.assertEqual(self.post(self.sales, 'system_team_create', data).status_code, 403)
        self.assertFalse(SalesTeam.objects.filter(code='http_created').exists())
        self.assertEqual(self.post(self.admin, 'system_team_create', data).status_code, 302)
        duplicate = self.post(self.admin, 'system_team_create', {**data, 'name': 'Must not replace'})
        self.assertEqual(duplicate.status_code, 200)
        row = SalesTeam.objects.get(site=self.site, code='http_created')
        self.assertEqual(row.name, 'Synthetic created team')
        self.assertEqual(AuditLog.objects.filter(action='sales_team_created', entity_id=row.pk).count(), 1)

    def test_audit_failure_rolls_back_form_privacy_and_team_creation(self):
        cases = (
            (self.marketing, 'marketing_form_create', self.form_data(code='http_rollback'),
                LeadFormDefinition, {'site': self.site, 'code': 'http_rollback'}),
            (self.marketing, 'privacy_request_register', dict(request_type='restrict',
                requester_email='rollback@example.invalid'), PrivacyRequest,
                {'site': self.site, 'requester_email': 'rollback@example.invalid'}),
            (self.admin, 'system_team_create', dict(site=self.site.pk, code='http_rollback',
                name='Synthetic rollback', enabled='on'), SalesTeam,
                {'site': self.site, 'code': 'http_rollback'}),
        )
        for actor, route, data, model, lookup in cases:
            with self.subTest(route=route):
                with patch('console.views.record_audit', side_effect=RuntimeError('Synthetic audit unavailable')):
                    response = self.post(actor, route, data)
                self.assertEqual(response.status_code, 500)
                self.assertFalse(model.objects.filter(**lookup).exists())

    def three_d_fixture(self):
        """Existing configuration writes only: no model download or new feature."""
        actor = get_user_model().objects.create_user('http-content', password='synthetic-only')
        actor.groups.add(Group.objects.get_or_create(name=GROUP_BY_ROLE[ROLE_CONTENT_OPS])[0])
        for capability in (ASSETS_READ, ASSETS_WRITE):
            ContentAccessGrant.objects.create(user=actor, site=self.site, capability=capability,
                                              reason='Synthetic retained HTTP')
        assets = [MediaAsset.objects.create(site=site, asset_type='model3d', original_name='synthetic.glb',
            file_ext='.glb', file_size_bytes=16, sha256='a' * 64,
            storage_path='storage/assets/models/2026/10/aaaaaaaaaaaaaaaa-synthetic.glb',
            public_path='/assets/models/2026/10/aaaaaaaaaaaaaaaa-synthetic.glb', mime_type='model/gltf-binary')
            for site in (self.site, self.other_site)]
        foreign_profile = ThreeDViewProfile.objects.create(site=self.other_site, asset=assets[1],
            code='http_foreign', name='Synthetic foreign')
        return actor, assets[0], assets[1], foreign_profile

    def test_existing_three_d_profile_writes_respect_asset_scope_and_site_grants(self):
        actor, asset, foreign_asset, foreign_profile = self.three_d_fixture()
        data = dict(code='http_profile', name='Synthetic profile', asset=asset.pk, status='active',
            background_color='#ffffff', camera_position_x='8', camera_position_y='5', camera_position_z='-8',
            camera_target_x='0', camera_target_y='0', camera_target_z='0', fov='60', allow_interaction='on')
        self.assertEqual(self.post(self.sales, 'three_d_profile_create', data).status_code, 403)
        self.assertEqual(self.post(actor, 'three_d_profile_create',
            {**data, 'asset': foreign_asset.pk}).status_code, 200)
        self.assertFalse(ThreeDViewProfile.objects.filter(site=self.site).exists())
        self.assertEqual(self.post(actor, 'three_d_profile_create', data).status_code, 302)
        row = ThreeDViewProfile.objects.get(site=self.site, code='http_profile')
        self.assertEqual(row.asset_id, asset.pk)
        self.assertEqual(self.post(actor, 'three_d_profile_edit', data, [foreign_profile.pk]).status_code, 404)
        self.assertEqual(self.post(actor, 'three_d_profile_edit',
            {**data, 'name': 'Synthetic revised profile'}, [row.pk]).status_code, 302)
        row.refresh_from_db()
        self.assertEqual(row.name, 'Synthetic revised profile')
        ContentAccessGrant.objects.filter(user=actor, capability=ASSETS_WRITE).update(enabled=False)
        self.assertEqual(self.post(actor, 'three_d_profile_edit', data, [row.pk]).status_code, 403)
        row.refresh_from_db()
        self.assertEqual(row.name, 'Synthetic revised profile')

    def test_existing_three_d_placement_writes_reject_foreign_profiles_and_revoked_grant(self):
        actor, asset, _foreign_asset, foreign_profile = self.three_d_fixture()
        profile = ThreeDViewProfile.objects.create(site=self.site, asset=asset, code='http_local', name='Synthetic local')
        foreign = ThreeDPlacement.objects.create(site=self.other_site, profile=foreign_profile,
            slot_code='homepage_hero', name='Synthetic foreign')
        data = dict(slot_code='homepage_hero', name='Synthetic placement', profile=profile.pk, enabled='on')
        self.assertEqual(self.post(self.sales, 'three_d_placement_create', data).status_code, 403)
        self.assertEqual(self.post(actor, 'three_d_placement_create',
            {**data, 'profile': foreign_profile.pk}).status_code, 200)
        self.assertFalse(ThreeDPlacement.objects.filter(site=self.site).exists())
        self.assertEqual(self.post(actor, 'three_d_placement_create', data).status_code, 302)
        row = ThreeDPlacement.objects.get(site=self.site, slot_code='homepage_hero')
        self.assertEqual(row.profile_id, profile.pk)
        self.assertEqual(self.post(actor, 'three_d_placement_edit', data, [foreign.pk]).status_code, 404)
        self.assertEqual(self.post(actor, 'three_d_placement_edit',
            {**data, 'name': 'Synthetic revised slot'}, [row.pk]).status_code, 302)
        row.refresh_from_db()
        self.assertEqual(row.name, 'Synthetic revised slot')
        ContentAccessGrant.objects.filter(user=actor, capability=ASSETS_WRITE).update(enabled=False)
        self.assertEqual(self.post(actor, 'three_d_placement_edit', data, [row.pk]).status_code, 403)
        row.refresh_from_db()
        self.assertEqual(row.name, 'Synthetic revised slot')
