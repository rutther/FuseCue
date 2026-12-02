from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
from django.core.management import call_command
from django.test import SimpleTestCase, override_settings


class ServiceNetworkTests(SimpleTestCase):
    @override_settings(DATABASES={'default':{'ENGINE':'django.db.backends.postgresql','HOST':'owned-pg','PORT':'5432'}})
    def test_deployment_catalog_inspection_never_calls_prepare(self):
        payload={'admin_password':'synthetic-'+'a'*40,'values':{},'marker_key':'b'*64,
                 'operation_id':'11111111-2222-4333-8444-555555555555','instance_id':'owned','mode':'inspect'}
        result={'ownership':'owned','database':'owned_database','quiescent':True,'sessions':[],
                'provision_lock_available':True,'recovery_authorized':False}
        output=StringIO()
        with patch('sys.stdin',StringIO(json.dumps(payload))), \
             patch('identity.management.commands.provision_database.PostgresProvisioner') as pg:
            pg.return_value.inspect.return_value=result
            call_command('provision_database',stdout=output)
            pg.return_value.prepare.assert_not_called()
            pg.return_value.inspect.assert_called_once_with(payload['operation_id'],payload['instance_id'])
        self.assertEqual(json.loads(output.getvalue()),{'status':'inspected','inspection':result})

    @override_settings(DATABASES={'default':{'ENGINE':'django.db.backends.postgresql','HOST':'owned-pg','PORT':'5432'}})
    def test_managed_provisioning_uses_approved_database_host_instead_of_app_loopback(self):
        payload={'admin_password':'synthetic-'+'a'*40,'values':{},'marker_key':'b'*64,
                 'operation_id':'11111111-2222-4333-8444-555555555555','instance_id':'owned'}
        with patch('sys.stdin',StringIO(json.dumps(payload))), \
             patch('identity.management.commands.provision_database.PostgresProvisioner') as pg:
            pg.return_value.prepare.return_value={'database':'owned_database'}
            call_command('provision_database',stdout=StringIO())
        self.assertEqual(pg.call_args.args[0]['host'],'owned-pg')
        self.assertEqual(str(pg.call_args.args[0]['port']),'5432')

    def settings_probe(self,*,cookie_names=False,**values):
        import service
        source=Path(service.__file__).resolve().parent/'settings.py'
        fields=['SESSION_COOKIE_NAME','CSRF_COOKIE_NAME'] if cookie_names else ['SESSION_COOKIE_SECURE','CSRF_COOKIE_SECURE','SECURE_PROXY_SSL_HEADER']
        script=('import runpy,json,sys; sys.path.insert(0,'+repr(str(source.parent.parent))+'); s=runpy.run_path('+repr(str(source))+'); print(json.dumps({k:s.get(k) for k in '+repr(fields)+'}))')
        env={k:v for k,v in os.environ.items() if not k.startswith('CONVERSATIONS_')}
        env.update(CONVERSATIONS_SECRET_KEY='synthetic-service-settings-test-only',**values)
        return subprocess.run([sys.executable,'-I','-c',script],capture_output=True,env=env,timeout=15)

    def test_restored_same_business_on_two_approved_origins_has_separate_session_and_csrf_cookies(self):
        values={'CONVERSATIONS_INSTANCE_ID':'original-business','CONVERSATIONS_LOCAL_HTTP':'1',
            'CONVERSATIONS_ALLOWED_HOSTS':'127.0.0.1,localhost'}
        def names(origin):
            result=self.settings_probe(cookie_names=True,CONVERSATIONS_PUBLIC_URL=origin,**values)
            self.assertEqual(result.returncode,0,result.stderr)
            return json.loads(result.stdout)
        first=names('http://127.0.0.1:19071/')
        second=names('http://127.0.0.1:19072/')
        self.assertNotEqual(first['SESSION_COOKIE_NAME'],second['SESSION_COOKIE_NAME'])
        self.assertNotEqual(first['CSRF_COOKIE_NAME'],second['CSRF_COOKIE_NAME'])
        self.assertEqual(first,names('http://127.0.0.1:19071'))

    def test_cookie_scope_normalizes_equivalent_https_origins_and_keeps_businesses_distinct(self):
        def names(identity,origin):
            result=self.settings_probe(cookie_names=True,CONVERSATIONS_INSTANCE_ID=identity,CONVERSATIONS_PUBLIC_URL=origin)
            self.assertEqual(result.returncode,0,result.stderr)
            return json.loads(result.stdout)
        self.assertEqual(names('original','https://CHAT.example.com'),names('original','https://chat.example.com:443/'))
        self.assertNotEqual(names('original','https://chat.example.com/'),names('other','https://chat.example.com/'))

    def test_only_explicit_loopback_tunnel_configuration_allows_http_session_cookies(self):
        result=self.settings_probe(CONVERSATIONS_LOCAL_HTTP='1',CONVERSATIONS_PUBLIC_URL='http://127.0.0.1:19022/',
                                   CONVERSATIONS_ALLOWED_HOSTS='127.0.0.1,localhost')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout),{'SESSION_COOKIE_SECURE':False,'CSRF_COOKIE_SECURE':False,'SECURE_PROXY_SSL_HEADER':None})
        unsafe=self.settings_probe(CONVERSATIONS_LOCAL_HTTP='1',CONVERSATIONS_PUBLIC_URL='http://example.com/',
                                   CONVERSATIONS_ALLOWED_HOSTS='example.com')
        self.assertNotEqual(unsafe.returncode,0)

    def test_secure_defaults_and_explicit_https_proxy_are_preserved(self):
        default=self.settings_probe()
        self.assertEqual(default.returncode,0,default.stderr)
        self.assertTrue(json.loads(default.stdout)['SESSION_COOKIE_SECURE'])
        proxy=self.settings_probe(CONVERSATIONS_TRUST_PROXY='1',CONVERSATIONS_PUBLIC_URL='https://chat.example.com/',
                                  CONVERSATIONS_ALLOWED_HOSTS='chat.example.com,127.0.0.1')
        self.assertEqual(proxy.returncode,0,proxy.stderr)
        self.assertEqual(json.loads(proxy.stdout)['SECURE_PROXY_SSL_HEADER'],['HTTP_X_FORWARDED_PROTO','https'])
        unsafe=self.settings_probe(CONVERSATIONS_TRUST_PROXY='1',CONVERSATIONS_PUBLIC_URL='http://127.0.0.1:19022/',
                                   CONVERSATIONS_ALLOWED_HOSTS='127.0.0.1')
        self.assertNotEqual(unsafe.returncode,0)

    def test_literal_ipv6_hosts_match_djangos_bracketed_host_contract(self):
        local=self.settings_probe(CONVERSATIONS_LOCAL_HTTP='1',CONVERSATIONS_PUBLIC_URL='http://[::1]:19022/',
                                  CONVERSATIONS_ALLOWED_HOSTS='[::1],localhost,127.0.0.1')
        self.assertEqual(local.returncode,0,local.stderr)
        self.assertFalse(json.loads(local.stdout)['SESSION_COOKIE_SECURE'])
        proxy=self.settings_probe(CONVERSATIONS_TRUST_PROXY='1',CONVERSATIONS_PUBLIC_URL='https://[fd00::1]:8443/',
                                  CONVERSATIONS_ALLOWED_HOSTS='[fd00::1],127.0.0.1')
        self.assertEqual(proxy.returncode,0,proxy.stderr)
