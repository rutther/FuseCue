from importlib import import_module

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.auth.models import Group
from django.db import connection
from django.test import TestCase
from django.test import RequestFactory
from django.template.loader import render_to_string
from django.urls import reverse

from console.access import GROUP_BY_ROLE, ROLE_SALES, ROLE_SYSTEM_ADMIN
from console.models import AuditLog
from sitecore.models import MediaAsset, Site, SiteLocale


def branding_module(testcase):
    try:
        return import_module('console.branding')
    except ModuleNotFoundError:
        testcase.fail('console.branding is missing')


def branding_form_class(testcase):
    try:
        module = import_module('console.branding_forms')
    except ModuleNotFoundError:
        testcase.fail('console.branding_forms is missing')
    return module.ConsoleBrandingForm


class ConsoleBrandingContractTests(TestCase):
    unmanaged_models = (Site, MediaAsset)

    @classmethod
    def setUpClass(cls):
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
        self.site = Site.objects.create(
            code='siteos_demo',
            name='Branding test site',
            default_locale='en',
            config_json={'unrelated': {'preserve': True}},
        )
        self.other_site = Site.objects.create(
            code='other_brand_site',
            name='Other branding test site',
            default_locale='en',
        )
        self.logo = self.asset(
            site=self.site,
            digest='1' * 64,
            public_path='/assets/images/brand-logo.png',
        )
        self.other_logo = self.asset(
            site=self.other_site,
            digest='2' * 64,
            public_path='/assets/images/other-logo.png',
        )
        self.video = self.asset(
            site=self.site,
            digest='3' * 64,
            public_path='/assets/videos/not-a-logo.mp4',
            asset_type='video',
            file_ext='.mp4',
            mime_type='video/mp4',
        )

    @staticmethod
    def asset(
        *,
        site,
        digest,
        public_path,
        asset_type='image',
        file_ext='.png',
        mime_type='image/png',
    ):
        return MediaAsset.objects.create(
            site=site,
            asset_type=asset_type,
            original_name=public_path.rsplit('/', 1)[-1],
            title='Brand asset',
            mime_type=mime_type,
            file_ext=file_ext,
            file_size_bytes=128,
            sha256=digest,
            storage_path='storage' + public_path,
            public_path=public_path,
            status='active',
            created_by='test',
        )

    def test_defaults_and_valid_site_image_resolve_to_one_stable_contract(self):
        branding = branding_module(self)

        defaults = branding.load_console_brand(site=self.site)
        self.assertEqual(defaults['name'], 'Vorntek')
        self.assertEqual(defaults['subtitle'], '获客与销售运营')
        self.assertEqual(defaults['browser_title'], 'Vorntek 后台')
        self.assertEqual(defaults['logo_url'], '/static/console/vorntekLogo.png')
        self.assertEqual(defaults['home_url'], '/admin/workbench/')

        self.site.config_json = {
            'console_branding': {
                'name': '  Operations Hub  ',
                'subtitle': '  Global sales workspace  ',
                'browser_title': '  Operations Console  ',
                'logo_asset_id': self.logo.pk,
                'home_url': '/admin/sales/leads/',
            }
        }
        self.site.save(update_fields=['config_json', 'updated_at'])

        selected = branding.load_console_brand(site=self.site)
        self.assertEqual(selected['name'], 'Operations Hub')
        self.assertEqual(selected['subtitle'], 'Global sales workspace')
        self.assertEqual(selected['browser_title'], 'Operations Console')
        self.assertEqual(selected['logo_url'], self.logo.public_path)
        self.assertEqual(selected['logo_asset_id'], self.logo.pk)
        self.assertEqual(selected['home_url'], '/admin/sales/leads/')
        self.assertRegex(selected['version'], r'^[0-9a-f]{64}$')

    def test_invalid_stored_values_and_unusable_assets_fall_back_without_external_urls(self):
        branding = branding_module(self)

        for logo_asset_id in (self.other_logo.pk, self.video.pk, 999999):
            with self.subTest(logo_asset_id=logo_asset_id):
                Site.objects.filter(pk=self.site.pk).update(config_json={
                    'console_branding': {
                        'name': '',
                        'subtitle': '',
                        'browser_title': '',
                        'logo_asset_id': logo_asset_id,
                        'home_url': 'https://attacker.invalid/collect',
                    }
                })
                self.site.refresh_from_db()
                selected = branding.load_console_brand(site=self.site)
                self.assertEqual(selected['name'], 'Vorntek')
                self.assertEqual(selected['logo_url'], '/static/console/vorntekLogo.png')
                self.assertEqual(selected['logo_asset_id'], None)
                self.assertEqual(selected['home_url'], '/admin/workbench/')

    def test_form_rejects_cross_site_non_image_and_external_destination(self):
        Form = branding_form_class(self)
        base = {
            'name': 'Operations Hub',
            'subtitle': 'Sales workspace',
            'browser_title': 'Operations Console',
            'version': 'a' * 64,
        }

        for logo_asset, home_url, expected_error in (
            (self.other_logo, '/admin/workbench/', '请选择本站可用的图片素材'),
            (self.video, '/admin/workbench/', '请选择本站可用的图片素材'),
            (self.logo, 'https://attacker.invalid/', '只能填写本站路径'),
            (self.logo, '//attacker.invalid/', '只能填写本站路径'),
            (self.logo, '\\admin\\workbench\\', '只能填写本站路径'),
        ):
            with self.subTest(logo_asset=logo_asset.pk, home_url=home_url):
                form = Form(
                    {**base, 'logo_asset': str(logo_asset.pk), 'home_url': home_url},
                    site=self.site,
                )
                self.assertFalse(form.is_valid())
                self.assertIn(expected_error, str(form.errors))

    def test_locked_save_preserves_other_site_config_and_rejects_stale_version(self):
        branding = branding_module(self)
        current = branding.load_console_brand(site=self.site)
        saved = branding.save_console_brand(
            site=self.site,
            expected_version=current['version'],
            values={
                'name': 'Operations Hub',
                'subtitle': 'Global sales workspace',
                'browser_title': 'Operations Console',
                'logo_asset_id': self.logo.pk,
                'home_url': '/admin/workbench/',
            },
        )
        self.assertEqual(saved['name'], 'Operations Hub')
        self.site.refresh_from_db()
        self.assertEqual(self.site.config_json['unrelated'], {'preserve': True})
        self.assertEqual(
            self.site.config_json['console_branding']['logo_asset_id'],
            self.logo.pk,
        )

        with self.assertRaises(branding.ConsoleBrandingConflict):
            branding.save_console_brand(
                site=self.site,
                expected_version=current['version'],
                values={
                    'name': 'Stale overwrite',
                    'subtitle': 'Must not persist',
                    'browser_title': 'Stale',
                    'logo_asset_id': None,
                    'home_url': '/admin/workbench/',
                },
            )
        self.site.refresh_from_db()
        self.assertEqual(
            self.site.config_json['console_branding']['name'],
            'Operations Hub',
        )


class ConsoleBrandingViewTests(TestCase):
    unmanaged_models = (Site, SiteLocale, MediaAsset, AuditLog)

    @classmethod
    def setUpClass(cls):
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
        self.site = Site.objects.create(
            code='siteos_demo',
            name='Branding view site',
            default_locale='en',
            enabled=True,
            config_json={'unrelated': 'keep'},
        )
        SiteLocale.objects.create(
            site=self.site,
            locale_code='en',
            label='English',
            is_default=True,
            enabled=True,
        )
        self.logo = MediaAsset.objects.create(
            site=self.site,
            asset_type='image',
            original_name='console-logo.png',
            title='Console logo',
            mime_type='image/png',
            file_ext='.png',
            file_size_bytes=128,
            sha256='4' * 64,
            storage_path='storage/assets/images/console-logo.png',
            public_path='/assets/images/console-logo.png',
            status='active',
            created_by='test',
        )
        system_group = Group.objects.create(name=GROUP_BY_ROLE[ROLE_SYSTEM_ADMIN])
        sales_group = Group.objects.create(name=GROUP_BY_ROLE[ROLE_SALES])
        User = get_user_model()
        self.admin = User.objects.create_user('brand-admin', password='Test-password-234')
        self.admin.groups.add(system_group)
        self.sales = User.objects.create_user('brand-sales', password='Test-password-234')
        self.sales.groups.add(sales_group)

    def test_system_admin_can_open_branding_workspace_but_sales_cannot(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('console:system_branding'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '系统品牌')
        self.assertContains(response, '实时预览')
        self.assertContains(response, 'Vorntek')
        self.assertContains(response, 'Console logo')

        self.client.force_login(self.sales)
        denied = self.client.get(reverse('console:system_branding'))
        self.assertEqual(denied.status_code, 403)

    def test_valid_post_updates_brand_and_records_audit(self):
        branding = branding_module(self)
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse('console:system_branding'),
            {
                'version': branding.load_console_brand(site=self.site)['version'],
                'name': 'Global Operations',
                'subtitle': '客户与增长工作台',
                'browser_title': 'Global Operations Console',
                'logo_asset': str(self.logo.pk),
                'home_url': '/admin/workbench/',
            },
        )
        self.assertRedirects(response, reverse('console:system_branding'))
        self.site.refresh_from_db()
        self.assertEqual(self.site.config_json['unrelated'], 'keep')
        self.assertEqual(self.site.config_json['console_branding']['name'], 'Global Operations')
        audit = AuditLog.objects.get(action='console_branding_updated')
        self.assertEqual(audit.after_json['name'], 'Global Operations')

    def test_stale_post_is_rejected_without_overwriting_newer_brand(self):
        branding = branding_module(self)
        stale_version = branding.load_console_brand(site=self.site)['version']
        branding.save_console_brand(
            site=self.site,
            expected_version=stale_version,
            values={
                'name': 'Already saved',
                'subtitle': 'Newer value',
                'browser_title': 'Already saved console',
                'logo_asset_id': None,
                'home_url': '/admin/workbench/',
            },
        )
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse('console:system_branding'),
            {
                'version': stale_version,
                'name': 'Stale overwrite',
                'subtitle': 'Must not persist',
                'browser_title': 'Stale console',
                'logo_asset': '',
                'home_url': '/admin/workbench/',
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '已被其他管理员更新')
        self.site.refresh_from_db()
        self.assertEqual(self.site.config_json['console_branding']['name'], 'Already saved')

    def test_shared_brand_contract_reaches_legacy_v2_and_login_templates(self):
        branding = branding_module(self)
        current = branding.load_console_brand(site=self.site)
        branding.save_console_brand(
            site=self.site,
            expected_version=current['version'],
            values={
                'name': 'One Console',
                'subtitle': 'One operating workspace',
                'browser_title': 'One Console Admin',
                'logo_asset_id': self.logo.pk,
                'home_url': '/admin/workbench/',
            },
        )
        request = RequestFactory().get('/admin/login/')
        request.user = AnonymousUser()
        common = {'nav_items': [], 'preview_site_url': '/'}

        login_html = render_to_string('console/login.html', {}, request=request)
        legacy_html = render_to_string(
            'console/app_shell.html',
            {**common, 'console_home_url': '/admin/workbench/', 'page_payload': {'title': 'Page', 'pageType': 'form'}},
            request=request,
        )
        v2_html = render_to_string('console/v2/base.html', common, request=request)

        for html in (login_html, legacy_html, v2_html):
            self.assertIn('One Console', html)
            self.assertIn('One operating workspace', html)
            self.assertIn(self.logo.public_path, html)
