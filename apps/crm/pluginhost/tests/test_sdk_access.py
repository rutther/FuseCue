from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings

from pluginhost.models import PluginAccessGrant, PluginInstallation, PluginSiteState
from pluginhost.operations import register_artifact
from pluginhost.sdk_access import require_access, require_enabled
from pluginhost.tests import test_artifacts
from pluginhost.tests.database import SiteSchemaMixin
from sitecore.models import Site


class SDKAccessTests(SiteSchemaMixin, TestCase):
    def setUp(self):
        fixture = test_artifacts.SignedBundleTests()
        fixture.setUp()
        self.bundle = fixture.verify(fixture.bundle())
        self.artifact = register_artifact(self.bundle)
        self.installation = PluginInstallation.objects.create(plugin_id=self.bundle.plugin_id, artifact=self.artifact)
        self.site = Site.objects.create(code='sdk_a', name='SDK A')
        self.other = Site.objects.create(code='sdk_b', name='SDK B')
        self.user = get_user_model().objects.create_user('sdk-user', is_staff=True)
        for site in (self.site, self.other):
            PluginSiteState.objects.create(site=site, installation=self.installation, enabled=True)
        self.grant = PluginAccessGrant.objects.create(site=self.site, installation=self.installation,
                                                      user=self.user, permissions=['analytics.view'])
        override = override_settings(SITEOS_PLUGIN_SNAPSHOT=SimpleNamespace(bundles=(self.bundle,)))
        override.enable()
        self.addCleanup(override.disable)

    def test_grant_is_site_and_plugin_permission_scoped(self):
        context = require_access(self.user, self.bundle.plugin_id, self.site.pk, 'analytics.view')
        self.assertEqual(context.site.pk, self.site.pk)
        for site_id, permission in [(self.other.pk, 'analytics.view'), (self.site.pk, 'other.permission')]:
            with self.subTest(site_id=site_id, permission=permission), self.assertRaises(PermissionDenied):
                require_access(self.user, self.bundle.plugin_id, site_id, permission)

    def test_revocation_and_disabled_site_are_rechecked_without_cached_user_authority(self):
        require_access(self.user, self.bundle.plugin_id, self.site.pk, 'analytics.view')
        PluginAccessGrant.objects.filter(pk=self.grant.pk).update(enabled=False)
        with self.assertRaises(PermissionDenied):
            require_access(self.user, self.bundle.plugin_id, self.site.pk, 'analytics.view')
        PluginAccessGrant.objects.filter(pk=self.grant.pk).update(enabled=True)
        get_user_model().objects.filter(pk=self.user.pk).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            require_access(self.user, self.bundle.plugin_id, self.site.pk, 'analytics.view')
        Site.objects.filter(pk=self.site.pk).update(enabled=False)
        with self.assertRaises(PermissionDenied):
            require_enabled(self.bundle.plugin_id, self.site.pk)

    def test_group_membership_is_live_and_unknown_grant_permissions_never_expand_scope(self):
        group = Group.objects.create(name='SDK scoped operators')
        self.user.groups.add(group)
        self.grant.enabled = False
        self.grant.save(update_fields=['enabled'])
        PluginAccessGrant.objects.create(site=self.site, installation=self.installation,
                                          group=group, permissions=['analytics.view', 'host.root'])
        require_access(self.user, self.bundle.plugin_id, self.site.pk, 'analytics.view')
        with self.assertRaises(PermissionDenied):
            require_access(self.user, self.bundle.plugin_id, self.site.pk, 'host.root')
        self.user.groups.clear()
        with self.assertRaises(PermissionDenied):
            require_access(self.user, self.bundle.plugin_id, self.site.pk, 'analytics.view')

    def test_superuser_cannot_bypass_disabled_plugin_or_different_loaded_version(self):
        admin = get_user_model().objects.create_superuser('sdk-admin')
        require_access(admin, self.bundle.plugin_id, self.site.pk, 'analytics.view')
        PluginSiteState.objects.filter(site=self.site).update(enabled=False)
        with self.assertRaises(PermissionDenied):
            require_access(admin, self.bundle.plugin_id, self.site.pk, 'analytics.view')
        PluginSiteState.objects.filter(site=self.site).update(enabled=True)
        with override_settings(SITEOS_PLUGIN_SNAPSHOT=None), self.assertRaises(PermissionDenied):
            require_access(admin, self.bundle.plugin_id, self.site.pk, 'analytics.view')
