import copy
import unittest

from pluginhost.dependencies import DependencyError, plan_install, check_site_activation, check_removal
from pluginhost.tests import test_artifacts


class DependencyTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_artifacts.SignedBundleTests()
        self.fixture.setUp()

    def release(self, plugin_id, version='1.0.0', requires=None, **changes):
        manifest = copy.deepcopy(self.fixture.manifest)
        manifest.update(id=plugin_id, version=version, requires=requires or {},
                        django_apps=[plugin_id.replace('-', '_').replace('.', '_') + '.apps.Config'])
        manifest.update(changes)
        return self.fixture.verify(self.fixture.bundle(manifest=manifest))

    def test_generic_graph_orders_dependencies_and_noop_is_empty(self):
        core = self.release('vendor.foundation')
        channel = self.release('vendor.channel', requires={'vendor.foundation': '>=1,<2'})
        bridge = self.release('vendor.bridge', requires={'vendor.channel': '==1.*'})
        plan = plan_install({}, [bridge, core, channel], host_api='1.0.0')
        self.assertEqual(plan.install_order, ('vendor.foundation', 'vendor.channel', 'vendor.bridge'))
        self.assertEqual(plan_install({core.plugin_id: core}, [core], host_api='1.0.0').install_order, ())

    def test_missing_cycle_host_and_forward_version_conflicts(self):
        core = self.release('vendor.foundation')
        child = self.release('vendor.channel', requires={core.plugin_id: '>=2'})
        for installed, candidates, host in [
            ({}, [child], '1.0.0'), ({core.plugin_id: core}, [child], '1.0.0'),
            ({}, [core], '2.0.0'),
            ({}, [self.release('cycle.a', requires={'cycle.b': '>=0'}), self.release('cycle.b', requires={'cycle.a': '>=0'})], '1.0.0'),
        ]:
            with self.subTest(host=host), self.assertRaises(DependencyError):
                plan_install(installed, candidates, host_api=host)

    def test_upgrade_checks_reverse_dependencies_even_if_disabled(self):
        old = self.release('vendor.foundation')
        child = self.release('vendor.channel', requires={old.plugin_id: '<2'})
        newer = self.release(old.plugin_id, '2.0.0')
        with self.assertRaises(DependencyError):
            plan_install({old.plugin_id: old, child.plugin_id: child}, [newer], host_api='1.0.0')
        new_child = self.release(child.plugin_id, '2.0.0', requires={old.plugin_id: '>=2'})
        self.assertEqual(plan_install({old.plugin_id: old, child.plugin_id: child}, [new_child, newer], host_api='1.0.0').install_order,
                         (old.plugin_id, child.plugin_id))

    def test_same_version_cannot_be_replaced_and_ambiguous_candidates_fail(self):
        old = self.release('vendor.foundation')
        altered = self.release(old.plugin_id, name='altered')
        for installed, candidates in [({old.plugin_id: old}, [altered]), ({}, [old, altered]), ({}, [old, old])]:
            with self.subTest(count=len(candidates)), self.assertRaises(DependencyError):
                plan_install(installed, candidates, host_api='1.0.0')

    def test_rollback_checks_retained_schema_but_not_active_dependents_blanket_ban(self):
        current = self.release('vendor.foundation', '2.0.0', data_schema=2, compatible_data_schemas=[1, 2])
        child = self.release('vendor.channel', requires={current.plugin_id: '>=1,<3'})
        old = self.release(current.plugin_id)
        state = {current.plugin_id: current, child.plugin_id: child}
        with self.assertRaises(DependencyError):
            plan_install(state, [old], host_api='1.0.0', retained_schemas={old.plugin_id: 2})
        compatible = self.release(old.plugin_id, '1.1.0', compatible_data_schemas=[1, 2])
        plan = plan_install(state, [compatible], host_api='1.0.0', retained_schemas={old.plugin_id: 2})
        self.assertEqual(plan.install_order, (old.plugin_id,))

    def test_activation_and_removal_are_separate_and_never_cascade(self):
        core = self.release('vendor.foundation')
        child = self.release('vendor.channel', requires={core.plugin_id: '>=1'})
        installed = {core.plugin_id: core, child.plugin_id: child}
        with self.assertRaises(DependencyError):
            check_site_activation(installed, set(), child.plugin_id, enable=True)
        self.assertIsNone(check_site_activation(installed, {core.plugin_id}, child.plugin_id, enable=True))
        with self.assertRaises(DependencyError):
            check_site_activation(installed, set(installed), core.plugin_id, enable=False)
        self.assertIsNone(check_site_activation(installed, {core.plugin_id}, core.plugin_id, enable=False))
        with self.assertRaises(DependencyError):
            check_removal(installed, core.plugin_id, active_sites={})
        with self.assertRaises(DependencyError):
            check_removal(installed, child.plugin_id, active_sites={'site-a': {child.plugin_id}})
        self.assertIsNone(check_removal(installed, child.plugin_id, active_sites={}))

    def test_packages_cannot_shadow_each_others_app_import_roots(self):
        one = self.release('vendor.one')
        other = self.release('vendor.two', django_apps=one.manifest['django_apps'])
        with self.assertRaises(DependencyError):
            plan_install({one.plugin_id: one}, [other], host_api='1.0.0')
