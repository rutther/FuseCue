import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class CandidateIntegrationTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('SITEOS_PLUGIN_NATIVE_TEST') == '1', 'Real installed conversation package and PostgreSQL')
    def test_actual_conversation_package_domain_concurrency_and_retained_reinstall(self):
        with tempfile.TemporaryDirectory(prefix='siteos-installer-test-') as directory:
            command = [sys.executable, str(Path(__file__).with_name('installer_driver.py')), directory,
                       '--native-pg', '--execute', '--business-core']
            result = subprocess.run(command, capture_output=True, timeout=720)
            self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', 'replace'))
            report = json.loads(result.stdout)
            self.assertEqual(report['lifecycle_actions'], ['install', 'enable', 'disable', 'uninstall', 'install'])
            self.assertEqual(report['domain']['database'], 'postgresql')
            self.assertGreaterEqual(report['domain']['tests_run'], 25)
            self.assertTrue(report['domain']['installed_code_only'])
            self.assertEqual(report['domain']['concurrency_checks'], 3)
            self.assertEqual(report['retained_seed_rows'], 2)
            self.assertEqual(report['sdk_unauthenticated_status'], 302)
            self.assertEqual(report['sdk_foreign_site_status'], 403)
            self.assertEqual(report['sdk_disabled_status'], 403)
            self.assertEqual(report['sdk_asset_status'], 200)
            self.assertEqual(report['sdk_api_count'], 2)
            print('ACTUAL_CONVERSATIONS_PLUGIN_LIFECYCLE ' + json.dumps(report), flush=True)

    @unittest.skipUnless(os.environ.get('SITEOS_PLUGIN_NATIVE_TEST') == '1', 'Real Linux supervisor and PostgreSQL lifecycle')
    def test_actual_worker_supervisor_http_install_uninstall_and_retained_reinstall(self):
        with tempfile.TemporaryDirectory(prefix='siteos-installer-test-') as directory:
            command = [sys.executable, str(Path(__file__).with_name('installer_driver.py')), directory, '--native-pg', '--execute']
            result = subprocess.run(command, capture_output=True, timeout=600)
            self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', 'replace'))
            report = json.loads(result.stdout)
            self.assertEqual(report['lifecycle_actions'], ['install', 'enable', 'disable', 'uninstall', 'install'])
            self.assertEqual(report['http_status'], 200)
            self.assertEqual(report['retained_seed_rows'], 1)
            self.assertTrue(report['same_artifact_reinstalled'])
            self.assertEqual(report['sealed_migration_rows'], 1)
            self.assertEqual(report['successful_operations'], 5)
            self.assertEqual(report['sdk_api_count'], 1)
            self.assertEqual(report['sdk_unauthenticated_status'], 401)
            self.assertEqual(report['sdk_foreign_site_status'], 403)
            self.assertEqual(report['sdk_disabled_status'], 403)
            print('ACTUAL_SUPERVISED_PLUGIN_LIFECYCLE ' + json.dumps(report), flush=True)

    def test_real_new_process_migration_replay_and_health(self):
        with tempfile.TemporaryDirectory(prefix='siteos-installer-test-') as directory:
            command = [sys.executable, str(Path(__file__).with_name('installer_driver.py')), directory]
            if os.environ.get('SITEOS_PLUGIN_NATIVE_TEST') == '1':
                command.append('--native-pg')
            result = subprocess.run(command, capture_output=True, timeout=240)
            self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', 'replace'))
            report = json.loads(result.stdout)
            self.assertEqual(report['seed_rows_after_replay'], 1)
            self.assertEqual(report['sealed_migration_rows'], 1)
            self.assertEqual(report['first_migrations'], 1)
            self.assertEqual(report['replay_migrations'], 0)
            self.assertEqual(report['health'], 'ok')
