from types import SimpleNamespace
from unittest.mock import patch
from django.core import signing
from django.test import SimpleTestCase
from pluginhost.tests.test_service_install_client import AGENTS,CATALOG
from pluginhost.tests.test_service_install_forms import SNAPSHOT


class InstallApprovalTests(SimpleTestCase):
    def test_approval_binds_operator_browser_target_and_explicit_instance(self):
        from pluginhost.service_install.approval import issue,read
        from pluginhost.service_install.client import Target
        selected=Target(key='local',**AGENTS['local']);actor=SimpleNamespace(pk=10)
        token=issue(actor,session_key='owned-browser-session',selected=selected,catalog=CATALOG,inventory=[SNAPSHOT])
        approved=read(token,actor=actor,session_key='owned-browser-session',selected=selected)
        self.assertEqual(approved['catalog']['instance_id'],'owned-target')
        for changes in ({'actor':SimpleNamespace(pk=11)},{'session_key':'another-browser'},
                        {'selected':Target(key='local',**{**AGENTS['local'],'instance_id':'replaced'})}):
            with self.assertRaises(ValueError):read(token,**{'actor':actor,'session_key':'owned-browser-session','selected':selected,**changes})
        self.assertNotIn('owned-browser-session',token)

    def test_expired_approval_is_rejected(self):
        from pluginhost.service_install.approval import issue,read
        from pluginhost.service_install.client import Target
        selected=Target(key='local',**AGENTS['local']);actor=SimpleNamespace(pk=10)
        with patch('django.core.signing.time.time',return_value=1000):
            token=issue(actor,session_key='owned-browser-session',selected=selected,catalog=CATALOG,inventory=[SNAPSHOT])
        with patch('django.core.signing.time.time',return_value=1301),self.assertRaises(ValueError):
            read(token,actor=actor,session_key='owned-browser-session',selected=selected)
