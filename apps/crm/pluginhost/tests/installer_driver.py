"""Independent fixture exercising production candidate commands, never a demo host."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import uuid

APP = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(APP))


def execute_lifecycle(root, actor, artifact, operation, *, business_core=False):
    import socket
    import subprocess
    import time
    started = time.monotonic()
    from pluginhost.models import PluginControl, PluginInstallation, PluginOperation, PluginAppliedMigration, PluginSiteState
    from pluginhost.operations import submit_operation
    from pluginhost.runtime_service import probe_runtime, RuntimeServiceFailure, stop_process_group
    from django.db import connection
    with socket.socket() as port_socket:
        port_socket.bind(('127.0.0.1', 0))
        port = port_socket.getsockname()[1]
    socket_path = root / 'control.sock'
    health_url = 'http://127.0.0.1:' + str(port) + '/healthz/'
    config = root / 'service.json'
    config.write_text(json.dumps({'argv': [sys.executable, '-m', 'gunicorn', 'siteos_admin.wsgi:application',
                                         '--bind', '127.0.0.1:' + str(port), '--workers', '2', '--timeout', '30'],
                                 'cwd': str(APP), 'socket': str(socket_path), 'health_url': health_url}))
    environment = {**os.environ, 'PYTHONPATH': os.pathsep.join([str(root), str(APP)]),
                   'SITEOS_PLUGIN_CONTROL_PLANE_ONLY': '1'}
    supervisor = worker = None
    logs = root / 'process.log'
    completed = []
    timings = []
    with logs.open('wb') as log:
        try:
            supervisor = subprocess.Popen([sys.executable, str(APP / 'manage.py'), 'plugin_supervisor', '--config', str(config)],
                                          env=environment, cwd=APP, stdout=log, stderr=log, start_new_session=True)
            # Use the same readiness window as ControlledService.observe;
            # a cold first Gunicorn start also imports the full Django host.
            deadline = time.monotonic() + 45
            last_probe = 'waiting for the supervisor'
            while time.monotonic() < deadline:
                if supervisor.poll() is not None:
                    raise RuntimeError('Supervisor exited before readiness')
                try:
                    status, runtime = probe_runtime(health_url)
                    last_probe = f'HTTP {status}, mode={runtime.get("mode")}'
                    if status == 200:
                        break
                except RuntimeServiceFailure as error:
                    last_probe = str(error)
                time.sleep(.1)
            else:
                raise RuntimeError(f'Initial host did not become ready in {time.monotonic() - started:.1f}s: {last_probe}')
            worker = subprocess.Popen([sys.executable, str(APP / 'manage.py'), 'plugin_worker', '--socket', str(socket_path)],
                                      env=environment, cwd=APP, stdout=log, stderr=log, start_new_session=True)

            def await_operation(current):
                # An install crosses verification, migration, health and handoff.
                # Each production phase has its own deadline.
                deadline = time.monotonic() + 300
                last_phase = None
                while time.monotonic() < deadline:
                    current.refresh_from_db()
                    if current.phase != last_phase:
                        last_phase = current.phase
                        phase_deadline = time.monotonic() + 100
                    elif time.monotonic() > phase_deadline:
                        raise RuntimeError('Lifecycle stopped progressing at ' + current.phase)
                    if current.status == 'succeeded':
                        completed.append(current.action)
                        events = list(current.events.order_by('created_at', 'id'))
                        timings.append({'action': current.action, 'steps': [
                            {'code': event.code, 'phase': event.phase,
                             'seconds': round((event.created_at - events[0].created_at).total_seconds(), 3)}
                            for event in events]})
                        return
                    if current.status in ('failed', 'needs_recovery'):
                        raise RuntimeError('Lifecycle failed: ' + current.phase + '/' + current.error_code)
                    if worker.poll() is not None or supervisor.poll() is not None:
                        raise RuntimeError('Owned lifecycle process exited')
                    time.sleep(.1)
                raise RuntimeError('Lifecycle operation timed out at ' + current.phase)

            await_operation(operation)
            status, loaded = probe_runtime(health_url)
            if status != 200 or loaded['generation'] != PluginControl.objects.get(pk='deployment').active_generation_id:
                raise RuntimeError('Installed HTTP service identity mismatch')
            installed_id = PluginInstallation.objects.get(pk=artifact.plugin_id).artifact_id
            from django.test import Client
            from django.conf import settings
            from html.parser import HTMLParser
            from http.cookies import SimpleCookie
            from urllib.error import HTTPError
            from urllib.parse import urlencode, urlsplit
            from urllib.request import Request, ProxyHandler, HTTPRedirectHandler, build_opener
            from sitecore.models import Site
            site = Site.objects.create(code='fixture_sdk', name='SDK actual HTTP fixture')
            other_site = Site.objects.create(code='fixture_other', name='SDK unrelated site')
            authenticated = Client()
            authenticated.force_login(actor)
            session_cookie = settings.SESSION_COOKIE_NAME + '=' + authenticated.cookies[settings.SESSION_COOKIE_NAME].value
            opener = build_opener(ProxyHandler({}))
            def site_form_operation(action):
                class Forms(HTMLParser):
                    def __init__(self):
                        super().__init__()
                        self.current = None
                        self.forms = []
                    def handle_starttag(self, tag, attrs):
                        attrs = dict(attrs)
                        if tag == 'form':
                            self.current = {'action_url': attrs.get('action'), 'fields': {}}
                        elif tag == 'input' and self.current is not None and attrs.get('name'):
                            self.current['fields'][attrs['name']] = attrs.get('value', '')
                    def handle_endtag(self, tag):
                        if tag == 'form' and self.current is not None:
                            self.forms.append(self.current)
                            self.current = None
                base = 'http://127.0.0.1:' + str(port)
                with opener.open(Request(base + '/admin/system/plugins/' + artifact.plugin_id + '/',
                                         headers={'Cookie': session_cookie}), timeout=5) as response:
                    html = response.read(256 * 1024).decode()
                    cookie = SimpleCookie()
                    for value in response.headers.get_all('Set-Cookie', []):
                        cookie.load(value)
                forms = Forms()
                forms.feed(html)
                selected = [form for form in forms.forms if form['action_url'] == '/admin/system/plugins/site-operations/'
                            and form['fields'].get('site') == str(site.pk) and form['fields'].get('action') == action]
                if len(selected) != 1 or settings.CSRF_COOKIE_NAME not in cookie:
                    raise RuntimeError('Actual manager did not render one authorized site form')
                headers = {'Cookie': session_cookie + '; ' + settings.CSRF_COOKIE_NAME + '=' + cookie[settings.CSRF_COOKIE_NAME].value,
                           'Content-Type': 'application/x-www-form-urlencoded'}
                with opener.open(Request(base + selected[0]['action_url'], data=urlencode(selected[0]['fields']).encode(),
                                         headers=headers), timeout=5) as response:
                    operation_id = urlsplit(response.geturl()).path.rstrip('/').split('/')[-1]
                    response.read(256 * 1024)
                return PluginOperation.objects.get(pk=uuid.UUID(operation_id))
            await_operation(site_form_operation('enable'))
            domain = None
            retained_table = 'acceptance_records_record'
            retained_count = 1
            if business_core:
                probe = subprocess.run([sys.executable, str(Path(__file__).with_name('conversation_probe.py')),
                                         str(root), str(site.pk), str(actor.pk)], env={**environment,
                                         'SITEOS_PLUGIN_CONTROL_PLANE_ONLY': '0'}, cwd=APP,
                                         capture_output=True, timeout=50)
                if probe.returncode:
                    raise RuntimeError('Installed conversation probe failed:\n' + probe.stderr.decode('utf-8', 'replace')[-14000:])
                domain = json.loads(probe.stdout)
                retained_table = 'conversation_message'
                retained_count = 2
            class NoRedirect(HTTPRedirectHandler):
                def redirect_request(self, request, file, code, message, headers, new_url):
                    return None
            def sdk_request(site_id, authenticated=True):
                headers = {'Cookie': session_cookie} if authenticated else {}
                suffix = ('/admin/plugins/siteos.conversations/sites/' + str(site_id) + '/' if business_core
                          else '/api/plugins/acceptance.records/sites/' + str(site_id) + '/records/')
                url = 'http://127.0.0.1:' + str(port) + suffix
                try:
                    response = build_opener(ProxyHandler({}), NoRedirect()).open(Request(url, headers=headers), timeout=5)
                except HTTPError as error:
                    response = error
                with response:
                    return response.status, response.read(32768)
            sdk_status, body = sdk_request(site.pk)
            sdk_count = (2 if b'Synthetic installed package inbound' in body and b'Synthetic internal note' in body else None) if business_core else json.loads(body)['count'] if sdk_status == 200 else None
            asset_status = None
            if business_core:
                asset_url = ('http://127.0.0.1:' + str(port) + '/admin/plugins/siteos.conversations/sites/'
                              + str(site.pk) + '/resources/assets/workspace.css')
                with opener.open(Request(asset_url, headers={'Cookie': session_cookie}), timeout=5) as response:
                    asset_status = response.status
                    if b'.cv-workspace' not in response.read(65536):
                        raise RuntimeError('Installed CSS did not come from the signed package')
            unauthenticated_status, _ = sdk_request(site.pk, authenticated=False)
            foreign_site_status, _ = sdk_request(other_site.pk)
            await_operation(site_form_operation('disable'))
            disabled_status, _ = sdk_request(site.pk)
            expected = (200, 2, 302, 403, 403) if business_core else (200, 1, 401, 403, 403)
            if (sdk_status, sdk_count, unauthenticated_status, foreign_site_status, disabled_status) != expected:
                raise RuntimeError('Actual plugin HTTP authorization did not match SDK contract')
            for action in ('uninstall', 'install'):
                current = submit_operation(actor=actor, action=action, plugin_id=artifact.plugin_id,
                                           artifact=artifact if action == 'install' else None,
                                           expected_revision=PluginControl.objects.get(pk='deployment').revision,
                                           idempotency_key='fixture-' + action + '-replay')
                await_operation(current)
                with connection.cursor() as cursor:
                    cursor.execute('SELECT count(*) FROM ' + retained_table)
                    if cursor.fetchone()[0] != retained_count:
                        raise RuntimeError('Uninstall/reinstall changed retained data')
                if action == 'uninstall' and PluginInstallation.objects.get(pk=artifact.plugin_id).artifact_id is not None:
                    raise RuntimeError('Uninstall did not remove installation registration')
            status, loaded = probe_runtime(health_url)
            return {'protocol': 1, 'ok': True, 'database': connection.vendor, 'lifecycle_actions': completed,
                    'elapsed_seconds': round(time.monotonic() - started, 3),
                    'operation_timings': timings,
                    'http_status': status, 'loaded_generation': loaded['generation'], 'retained_seed_rows': retained_count,
                    'same_artifact_reinstalled': installed_id == PluginInstallation.objects.get(pk=artifact.plugin_id).artifact_id,
                    'sealed_migration_rows': PluginAppliedMigration.objects.count(),
                    'sdk_api_count': sdk_count, 'sdk_unauthenticated_status': unauthenticated_status,
                    'sdk_foreign_site_status': foreign_site_status, 'sdk_disabled_status': disabled_status,
                    'successful_operations': PluginOperation.objects.filter(status='succeeded').count(),
                    'domain': domain, 'sdk_asset_status': asset_status}
        except Exception as error:
            log.flush()
            # Only this synthetic, no-egress fixture may reveal bounded service
            # diagnostics; production worker never logs child output.
            detail = logs.read_bytes()[-16000:].decode('utf-8', 'replace')
            raise RuntimeError(str(error) + '\nSYNTHETIC PROCESS DIAGNOSTICS:\n' + detail) from None
        finally:
            stop_process_group(worker, grace=3)
            stop_process_group(supervisor, grace=5)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('directory', type=Path)
    parser.add_argument('--native-pg', action='store_true')
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--business-core', action='store_true')
    args = parser.parse_args()
    root = args.directory.resolve()
    if not root.is_dir() or not root.name.startswith('siteos-installer-test-') or any(root.iterdir()):
        raise SystemExit('Empty owned synthetic fixture directory required')
    if args.native_pg and os.environ.get('SITEOS_PLUGIN_NATIVE_TEST') != '1':
        raise SystemExit('Explicit native isolation required')
    database_name = 'pluginhost_driver_' + uuid.uuid4().hex[:10] + '_test'
    admin_connection = None
    if args.native_pg:
        import psycopg
        from psycopg import sql
        fixture_password = os.environ['SITEOS_PLUGIN_TEST_DB_PASSWORD']
        admin_connection = psycopg.connect(dbname='postgres', host='127.0.0.1', port=5432,
                                           user='plugin_tests', password=fixture_password, autocommit=True)
        admin_connection.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(database_name)))
        database = {'ENGINE': 'django.db.backends.postgresql', 'NAME': database_name, 'USER': 'plugin_tests',
                    'PASSWORD': fixture_password, 'HOST': '127.0.0.1', 'PORT': '5432',
                    'OPTIONS': {'sslmode': 'disable'}}
    else:
        database = {'ENGINE': 'django.db.backends.sqlite3', 'NAME': str(root / 'synthetic.sqlite3')}
    try:
        os.environ.update(DJANGO_SETTINGS_MODULE='installer_fixture_settings', SITEOS_ADMIN_DEBUG='1',
                          SITEOS_ADMIN_SECRET_KEY='synthetic-installer-only', SITEOS_ADMIN_DATABASE_URL='',
                          SITEOS_ADMIN_SECURE_SSL_REDIRECT='0', SITEOS_META_RUNTIME_ENABLED='0',
                          SITEOS_WHATSAPP_ALLOW_LIVE_SEND='0', SITEOS_PLUGIN_ROOT=str(root / 'runtime'),
                          SITEOS_PLUGIN_UPLOAD_ROOT=str(root / 'uploads'), SITEOS_PLUGIN_TRUST_ROOTS_FILE=str(root / 'publishers.json'))
        for name in ('SITEOS_PLUGIN_CANDIDATE_GENERATION', 'SITEOS_PLUGIN_OPERATION_ID', 'SITEOS_PLUGIN_LEASE_TOKEN', 'SITEOS_PLUGIN_LEASE_EPOCH'):
            os.environ.pop(name, None)
        settings_code = 'from unittest.mock import patch\nwith patch("dotenv.load_dotenv"):\n from siteos_admin.settings import *\n'
        settings_code += 'DATABASES=' + repr({'default': database}) + '\n'
        settings_code += 'PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"]\nSITEOS_PLUGIN_SYNTHETIC_SQLITE=True\n'
        (root / 'installer_fixture_settings.py').write_text(settings_code, encoding='utf-8')
        sys.path.insert(0, str(root))
        import django
        django.setup()
        from django.apps import apps
        from django.db import connection
        from django.core.management import call_command
        call_command('migrate', 'auth', verbosity=0, interactive=False)
        if args.native_pg:
            migrations = APP / 'db/migrations'
            expected = {line.split(maxsplit=1)[1].strip(): line.split(maxsplit=1)[0]
                        for line in (migrations / 'SHA256SUMS').read_text().splitlines() if line.strip() and not line.startswith('#')}
            for path in sorted(migrations.glob('*.sql')):
                if hashlib.sha256(path.read_bytes()).hexdigest() != expected[path.name]:
                    raise RuntimeError('Fixture SQL identity mismatch')
                with connection.cursor() as cursor:
                    cursor.execute(path.read_text())
        else:
            with connection.schema_editor() as editor:
                for model in apps.get_models():
                    if not model._meta.managed:
                        editor.create_model(model)
        call_command('migrate', verbosity=0, interactive=False)
        from django.contrib.auth import get_user_model
        actor = get_user_model().objects.create_superuser('fixture-installer', password='synthetic-only')
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from pluginhost.artifacts import TrustRoot
        from pluginhost.builder import build_bundle
        from pluginhost.bootstrap import HOST_API, host_environment
        from pluginhost.child_process import run_child
        from pluginhost.generations import GenerationStore
        from pluginhost.lifecycle import plan_generation, mark_generation_ready, record_migration_success, record_health_success
        from pluginhost.migration_protocol import store_migration_plan
        from pluginhost.models import PluginAppliedMigration
        from pluginhost.operations import claim_operation, record_phase, register_artifact, renew_lease, submit_operation
        from pluginhost.tests.wheel_fixtures import make_wheel
        key = Ed25519PrivateKey.generate()
        public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        roots = {'fixture': TrustRoot(public)}
        (root / 'publishers.json').write_text(json.dumps({'schema_version': 1, 'publishers': {'fixture': {
            'public_key': base64.b64encode(public).decode(), 'revoked': False, 'allowed_plugin_ids': None}}}))
        name, wheel = make_wheel(name='acceptance-records', package='acceptance_records', extra={
            'acceptance_records/__init__.py': b'',
            'acceptance_records/apps.py': b'from django.apps import AppConfig\nclass RecordsConfig(AppConfig):\n name="acceptance_records"\n def get_plugin_definition(self):\n  from pluginhost.sdk import PluginDefinition,Route\n  from .views import records\n  return PluginDefinition("acceptance.records",routes=(Route("records","records/",records,"records.view",kind="api"),))\n',
            'acceptance_records/views.py': b'from django.http import JsonResponse\nfrom .models import Record\ndef records(request,*,context):\n return JsonResponse({"count":Record.objects.count(),"site_id":context.site.pk})\n',
            'acceptance_records/models.py': b'from django.db import models\nclass Record(models.Model):\n value=models.IntegerField()\n',
            'acceptance_records/migrations/__init__.py': b'',
            'acceptance_records/migrations/0001_initial.py': b'from django.db import migrations,models\ndef seed(apps,schema_editor):\n apps.get_model("acceptance_records","Record").objects.create(value=7)\nclass Migration(migrations.Migration):\n initial=True\n dependencies=[]\n operations=[migrations.CreateModel(name="Record",fields=[("id",models.BigAutoField(primary_key=True)),("value",models.IntegerField())]),migrations.RunPython(seed)]\n',
        })
        descriptor = {'schema_version': 1, 'id': 'acceptance.records', 'name': '独立迁移验收', 'version': '1.0.0', 'host_api': '>=1,<2',
                      'requires': {}, 'django_apps': ['acceptance_records.apps.RecordsConfig'], 'wheel_files': ['wheels/' + name],
                      'capabilities': [], 'permissions': ['records.view'], 'navigation': [], 'data_schema': 1, 'compatible_data_schemas': [1]}
        store = GenerationStore(root / 'runtime')
        if args.business_core:
            from pluginhost.first_party import build_source_bundle
            fixture_source = APP / 'first_party/siteos-conversations'
            source = fixture_source if fixture_source.is_dir() else APP.parents[1] / 'plugins/siteos-conversations'
            package_bytes = build_source_bundle(source, signing_key=key, key_id='fixture', host_api=HOST_API)
        else:
            package_bytes = build_bundle(descriptor, {'wheels/' + name: wheel}, signing_key=key, key_id='fixture', host_api=HOST_API)
        bundle = store.bundles.put(package_bytes, roots, host_api=HOST_API)
        artifact = register_artifact(bundle)
        operation = submit_operation(actor=actor, action='install', plugin_id=bundle.plugin_id, artifact=artifact,
                                     expected_revision=0, idempotency_key='fixture-install')
        if args.execute:
            if not args.native_pg:
                raise RuntimeError('Actual supervised lifecycle is a native Linux/PostgreSQL acceptance')
            from pluginhost.storage import BundleStore
            data = store.bundles._read(bundle.package_sha256, __import__('pluginhost.artifacts', fromlist=['ArchiveLimits']).ArchiveLimits())
            BundleStore(root / 'uploads').put(data, roots, host_api=HOST_API)
            print(json.dumps(execute_lifecycle(root, actor, artifact, operation, business_core=args.business_core)))
            return
        versions, imports = host_environment(APP / 'requirements.lock', source_root=APP)
        policy = dict(trust_roots=roots, host_api=HOST_API, host_versions=versions, host_imports=imports, python_version='.'.join(map(str, sys.version_info[:3])))
        with store.exclusive() as lock:
            lease = claim_operation(operation.pk, worker_id='fixture-executor')
            generation, selected = plan_generation(lease, [], candidate=bundle)
            record_phase(lease, 'staging')
            info = store.prepare(lock, generation.pk, selected, **policy)
            mark_generation_ready(lease, info)
            environment = {**os.environ, 'PYTHONPATH': os.pathsep.join([str(root), str(APP)]),
                           'SITEOS_PLUGIN_EXECUTOR_CHILD': '1', 'SITEOS_PLUGIN_CANDIDATE_GENERATION': str(generation.pk),
                           'SITEOS_PLUGIN_OPERATION_ID': str(lease.operation_id), 'SITEOS_PLUGIN_LEASE_TOKEN': str(lease.token),
                           'SITEOS_PLUGIN_LEASE_EPOCH': str(lease.epoch)}
            def step(value):
                result = run_child([sys.executable, str(APP / 'manage.py'), 'plugin_candidate', '--generation', str(generation.pk), '--step', value],
                                   cwd=APP, env=environment, heartbeat=lambda: renew_lease(lease), held_lock=lock)
                if result['generation'] != generation.pk or result['step'] != value:
                    raise RuntimeError('Candidate protocol mismatch')
                return result
            plan = step('plan')
            store_migration_plan(lease, plan['inventory'])
            record_phase(lease, 'migrating')
            first = step('migrate')
            repeated = step('migrate')
            record_migration_success(lease)
            record_phase(lease, 'health')
            health = step('health')
            record_health_success(lease)
            with connection.cursor() as cursor:
                cursor.execute('SELECT count(*) FROM acceptance_records_record')
                count = cursor.fetchone()[0]
            report = {'protocol': 1, 'ok': True, 'database': connection.vendor,
                      'seed_rows_after_replay': count, 'sealed_migration_rows': PluginAppliedMigration.objects.count(),
                      'first_migrations': first['migration_count'], 'replay_migrations': repeated['migration_count'], 'health': health['health']}
        print(json.dumps(report))
    finally:
        if 'django' in sys.modules:
            from django.db import connections
            connections.close_all()
        if admin_connection is not None:
            if not re.fullmatch(r'pluginhost_driver_[a-f0-9]{10}_test', database_name):
                raise RuntimeError('Fixture cleanup ownership mismatch')
            from psycopg import sql
            admin_connection.execute(sql.SQL('DROP DATABASE {} WITH (FORCE)').format(sql.Identifier(database_name)))
            admin_connection.close()


if __name__ == '__main__':
    main()
