"""A fixed channel worker owned by the existing service master, not a new daemon."""
import os
import json
from pathlib import Path
import select
import subprocess
import sys
import uuid
from threading import Event, Thread
from .worker_diagnostics import CATEGORIES, DiagnosticLog


class WorkerSupervisor:
    def __init__(self, failed):
        self.failed = failed
        self.process = None
        self.stopping = Event()
        self.monitor = None
        self.diagnostic_reader = None
        self.diagnostics = None
        self.last_diagnostic = None
        self.correlation = uuid.uuid4().hex

    def _launch(self, args, **kwargs):
        return subprocess.Popen(args, **kwargs)

    def start(self):
        if self.process is not None or os.name != 'posix':
            raise RuntimeError('A fresh Linux runtime is required.')
        reader, writer = os.pipe()
        self.diagnostic_reader, diagnostic_writer = os.pipe()
        try:
            self.diagnostics = DiagnosticLog()
            self.process = self._launch([sys.executable, '-B', '-m', 'service.worker_entry',
                '--ready-fd', str(writer), '--parent-pid', str(os.getpid()),
                '--diagnostic-fd', str(diagnostic_writer)],
                cwd=Path(__file__).resolve().parents[1], pass_fds=(writer, diagnostic_writer), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            os.close(writer)
            writer = None
            os.close(diagnostic_writer)
            diagnostic_writer = None
            # Cold Django startup competes with the installer's health probes on
            # small hosts. Keep this bounded and below the 90s readiness window.
            ready, _, _ = select.select([reader], [], [], 60)
            if not ready or os.read(reader, 1) != b'R' or self.process.poll() is not None:
                self._terminate()
                self._diagnose('startup_failed', fallback='ReadinessFailed')
                raise RuntimeError('Conversation channel worker did not become ready.')
        except BaseException:
            if self.diagnostics is not None and self.last_diagnostic is None:
                self._diagnose('spawn_failed')
            self.stop()
            raise
        finally:
            os.close(reader)
            if writer is not None:
                os.close(writer)
            if diagnostic_writer is not None:
                os.close(diagnostic_writer)
        self.monitor = Thread(target=self._watch, name='conversation-worker-monitor', daemon=True)
        self.monitor.start()

    def _watch(self):
        while not self.stopping.wait(.5):
            if self.process.poll() is not None:
                if not self.stopping.is_set():
                    self._diagnose('worker_failed')
                    self.failed()
                return

    def _diagnose(self, event, *, fallback=None):
        code = self.process.poll() if self.process is not None else None
        category = fallback or ('Terminated' if code is not None and code < 0 else 'ProcessExit')
        if self.diagnostic_reader is not None:
            ready, _, _ = select.select([self.diagnostic_reader], [], [], 0)
            if ready:
                for line in os.read(self.diagnostic_reader, 4096).splitlines():
                    try:
                        value = json.loads(line)
                        if isinstance(value, dict) and set(value) == {'category'} and value['category'] in CATEGORIES:
                            category = value['category']
                            break
                    except (ValueError, TypeError):
                        continue
        self.last_diagnostic = self.diagnostics.record(event=event, correlation=self.correlation,
            exit_code=code, category=category)

    def _terminate(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=45)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)

    def stop(self):
        self.stopping.set()
        self._terminate()
        if self.monitor is not None:
            self.monitor.join(timeout=2)
        if self.diagnostics is not None:
            if self.last_diagnostic is None:
                self._diagnose('worker_stopped')
            self.diagnostics.close()
        if self.diagnostic_reader is not None:
            os.close(self.diagnostic_reader)
            self.diagnostic_reader = None
