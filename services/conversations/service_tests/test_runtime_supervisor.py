import os
from pathlib import Path
import signal
import sys
from threading import Event
from unittest import TestCase
from unittest.mock import patch


class RuntimeSupervisorTests(TestCase):
    def test_slow_worker_can_become_ready_within_bounded_startup_budget(self):
        from unittest.mock import Mock
        from service.runtime_supervisor import WorkerSupervisor
        child = Mock()
        child.poll.return_value = None
        supervisor = WorkerSupervisor(Mock())
        def readiness(readers, writers, errors, timeout):
            # Actual signed runtime needed more than 20s while health probes ran.
            return (readers, [], []) if timeout >= 30 else ([], [], [])
        with patch('service.runtime_supervisor.os.name', 'posix'), \
                patch('service.runtime_supervisor.Path'), \
                patch('service.runtime_supervisor.os.pipe', return_value=(101, 102)), \
                patch('service.runtime_supervisor.os.close'), \
                patch('service.runtime_supervisor.os.read', return_value=b'R'), \
                patch('service.runtime_supervisor.select.select', side_effect=readiness) as wait, \
                patch('service.runtime_supervisor.Thread'), \
                patch('service.runtime_supervisor.DiagnosticLog'), \
                patch.object(supervisor, '_launch', return_value=child):
            supervisor.start()
        self.assertEqual(wait.call_args.args[3], 60)
        child.terminate.assert_not_called()

    def test_container_init_pid_is_a_valid_service_parent(self):
        from service.worker_entry import main
        from unittest.mock import Mock
        library = Mock()
        library.prctl.return_value = 0
        with patch('sys.argv', ['worker', '--parent-pid', '1', '--ready-fd', '8']), \
                patch('service.worker_entry.os.getppid', return_value=1), \
                patch('service.worker_entry.ctypes.CDLL', return_value=library), \
                patch('django.core.management.execute_from_command_line') as execute:
            main()
        execute.assert_called_once_with(['manage.py', 'conversation_worker', '--ready-fd', '8'])
        library.prctl.assert_called_once_with(1, signal.SIGTERM, 0, 0, 0)

    def test_worker_failure_is_reported_and_shutdown_reaps_owned_child(self):
        import subprocess
        from service.runtime_supervisor import WorkerSupervisor
        failed = Event()
        def child(arguments, **options):
            fd = int(arguments[arguments.index('--ready-fd') + 1])
            return subprocess.Popen([sys.executable, '-c',
                'import os,sys,time;os.write(int(sys.argv[1]),b"R");os.close(int(sys.argv[1]));time.sleep(30)', str(fd)], **options)
        supervisor = WorkerSupervisor(failed.set)
        with patch.object(supervisor, '_launch', side_effect=child):
            supervisor.start()
        pid = supervisor.process.pid
        os.kill(pid, signal.SIGTERM)
        self.assertTrue(failed.wait(5))
        supervisor.stop()
        self.assertIsNotNone(supervisor.process.returncode)

    def test_missing_readiness_does_not_start_healthy_web(self):
        import subprocess
        from service.runtime_supervisor import WorkerSupervisor
        def child(arguments, **options):
            return subprocess.Popen([sys.executable, '-c', 'raise SystemExit(1)'], **options)
        supervisor = WorkerSupervisor(lambda: self.fail('Unexpected runtime callback'))
        with patch.object(supervisor, '_launch', side_effect=child), self.assertRaises(RuntimeError):
            supervisor.start()
        self.assertIsNotNone(supervisor.process.returncode)

    def test_intentional_stop_does_not_report_runtime_failure(self):
        import subprocess
        from service.runtime_supervisor import WorkerSupervisor
        failed = Event()
        def child(arguments, **options):
            fd = int(arguments[arguments.index('--ready-fd') + 1])
            return subprocess.Popen([sys.executable, '-c',
                'import os,sys,time;os.write(int(sys.argv[1]),b"R");os.close(int(sys.argv[1]));time.sleep(30)', str(fd)], **options)
        supervisor = WorkerSupervisor(failed.set)
        with patch.object(supervisor, '_launch', side_effect=child):
            supervisor.start()
        supervisor.stop()
        self.assertFalse(failed.is_set())
