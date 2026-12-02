import os
from pathlib import Path
import tempfile
import unittest

from pluginhost.runtime_service import RuntimeServiceFailure, ServiceConfig, validate_probe


class RuntimeServicePolicyTests(unittest.TestCase):
    def test_service_commands_are_deployment_owned_and_probe_is_exact_loopback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = ServiceConfig.load_values({'argv': [os.path.abspath(os.sys.executable), '-m', 'gunicorn', 'siteos_admin.wsgi:application'],
                                               'cwd': str(root), 'socket': str(root/'control.sock'),
                                               'health_url': 'http://127.0.0.1:8000/healthz/'})
            self.assertEqual(config.cwd, root.resolve())
            for url in ['https://127.0.0.1:8000/healthz/', 'http://example.com/healthz/',
                        'http://127.0.0.1:8000/healthz/?token=secret', 'http://u:p@127.0.0.1:8000/healthz/']:
                with self.subTest(url=url), self.assertRaises(RuntimeServiceFailure):
                    validate_probe(url)

    def test_upload_cannot_supply_additional_command_fields_or_relative_executable(self):
        with tempfile.TemporaryDirectory() as directory:
            values = dict(argv=['relative-python', 'manage.py'], cwd=directory,
                          socket=str(Path(directory)/'c.sock'), health_url='http://127.0.0.1:8000/healthz/')
            with self.assertRaises(RuntimeServiceFailure):
                ServiceConfig.load_values(values)
            values['argv'][0] = os.sys.executable
            values['shell'] = True
            with self.assertRaises(RuntimeServiceFailure):
                ServiceConfig.load_values(values)
