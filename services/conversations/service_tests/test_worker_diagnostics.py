"""Real owned child processes; no database, customer or network operations."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from threading import Event
from unittest import TestCase
from unittest.mock import patch


class WorkerDiagnosticsTests(TestCase):
    def test_real_child_signal_has_correlated_bounded_safe_diagnostic(self):
        from service.runtime_supervisor import WorkerSupervisor
        failed = Event()
        def child(arguments, **options):
            fd = int(arguments[arguments.index('--ready-fd')+1])
            return subprocess.Popen([sys.executable, '-c',
                'import os,sys,time;os.write(int(sys.argv[1]),b"R");os.close(int(sys.argv[1]));time.sleep(30)', str(fd)], **options)
        with tempfile.TemporaryDirectory() as folder, patch('tempfile.tempdir', folder):
            supervisor = WorkerSupervisor(failed.set)
            try:
                with patch.object(supervisor, '_launch', side_effect=child):
                    supervisor.start()
                os.kill(supervisor.process.pid, signal.SIGTERM)
                self.assertTrue(failed.wait(5))
                diagnostic = getattr(supervisor, 'last_diagnostic', None)
                self.assertIsNotNone(diagnostic, 'Worker exit currently loses all structured diagnostics')
                self.assertEqual(diagnostic['exit_code'], -signal.SIGTERM)
                self.assertEqual(diagnostic['event'], 'worker_failed')
                self.assertEqual(diagnostic['category'], 'Terminated')
                self.assertRegex(diagnostic['correlation'], r'^[a-f0-9]{32}$')
                self.assertIn(diagnostic['correlation'], supervisor.diagnostics.path.read_text())
            finally:
                supervisor.stop()

    def test_child_exception_category_survives_but_raw_stderr_and_fields_do_not(self):
        from service.runtime_supervisor import WorkerSupervisor
        failed = Event()
        def child(arguments, **options):
            ready = int(arguments[arguments.index('--ready-fd')+1])
            diagnostic = int(arguments[arguments.index('--diagnostic-fd')+1])
            code = ('import os,sys,time;os.write(int(sys.argv[1]),b"R");os.close(int(sys.argv[1]));'
                'time.sleep(.2);os.write(2,b"SECRET-DIAGNOSTIC-CANARY");'
                'os.write(int(sys.argv[2]),b\'{"category":"OperationalError"}\\n\');raise SystemExit(3)')
            return subprocess.Popen([sys.executable, '-c', code, str(ready), str(diagnostic)], **options)
        with tempfile.TemporaryDirectory() as folder, patch('tempfile.tempdir', folder):
            supervisor = WorkerSupervisor(failed.set)
            try:
                with patch.object(supervisor, '_launch', side_effect=child):
                    supervisor.start()
                self.assertTrue(failed.wait(5))
                self.assertEqual(supervisor.last_diagnostic['category'], 'OperationalError')
                self.assertEqual(supervisor.last_diagnostic['exit_code'], 3)
                self.assertNotIn('SECRET-DIAGNOSTIC-CANARY', supervisor.diagnostics.path.read_text())
            finally:
                supervisor.stop()

    def test_rotation_is_finite_and_arbitrary_exception_names_are_not_recorded(self):
        from service.worker_diagnostics import DiagnosticLog, category
        with tempfile.TemporaryDirectory() as folder:
            log = DiagnosticLog(root=Path(folder)/'owned')
            try:
                for _ in range(900):
                    log.record(event='worker_failed', correlation='a'*32, exit_code=1,
                        category=category(type('SECRET-CATEGORY-CANARY', (RuntimeError,), {})('secret body')))
                paths = list(log.path.parent.glob('worker.jsonl*'))
                self.assertLessEqual(len(paths), 3)
                self.assertLessEqual(sum(path.stat().st_size for path in paths), 3*65536)
                text = ''.join(path.read_text() for path in paths)
                self.assertNotIn('CANARY', text)
                self.assertNotIn('secret body', text)
                self.assertIn('UnexpectedError', text)
                log.close()
                reopened = DiagnosticLog(root=log.path.parent)
                reopened.close()
            finally:
                log.close()
