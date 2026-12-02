import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

from pluginhost.child_process import ChildFailure, run_child
from pluginhost.generations import GenerationStore


class ChildProcessTests(unittest.TestCase):
    def execute(self, script, **kwargs):
        return run_child([sys.executable, '-c', script], cwd=Path.cwd(), env=dict(os.environ),
                         heartbeat=kwargs.pop('heartbeat', lambda: None), **kwargs)

    def test_checked_protocol_returns_structured_result(self):
        result = self.execute('import json;print(json.dumps({"protocol":1,"generation":7,"step":"health","ok":True}))')
        self.assertEqual(result['generation'], 7)

    def test_failure_and_malformed_output_do_not_disclose_child_output(self):
        for script in ['import sys;print("do-not-disclose-token");sys.exit(2)', 'print("do-not-disclose-token")']:
            with self.subTest(script=script), self.assertRaises(ChildFailure) as caught:
                self.execute(script)
            self.assertNotIn('do-not-disclose', str(caught.exception))

    def test_output_limit_and_timeout_terminate_owned_child(self):
        for script, options in [('print("x"*300000)', {'output_limit': 4096}),
                                ('import time;time.sleep(20)', {'timeout': .3})]:
            with self.subTest(options=options), self.assertRaises(ChildFailure):
                self.execute(script, **options)

    def test_heartbeat_failure_cancels_before_returning_success(self):
        calls = []
        def revoked():
            calls.append(True)
            if len(calls) > 1:
                raise PermissionError('revoked')
        with self.assertRaises(PermissionError):
            self.execute('import time;time.sleep(20)', heartbeat=revoked, timeout=.6)
        self.assertGreater(len(calls), 1)

    @unittest.skipIf(os.name == 'nt', 'POSIX inherited flock descriptor contract')
    def test_child_receives_same_open_lock_description(self):
        with tempfile.TemporaryDirectory() as directory:
            store = GenerationStore(directory)
            with store.exclusive() as lock:
                script = 'import os,json;fd=int(os.environ["SITEOS_PLUGIN_LOCK_FD"]);assert os.fstat(fd).st_ino==os.stat(os.environ["SITEOS_PLUGIN_LOCK_PATH"]).st_ino;print(json.dumps({"protocol":1,"ok":True}))'
                self.execute(script, held_lock=lock)

    @unittest.skipIf(os.name == 'nt', 'POSIX parent-death inherited flock contract')
    def test_killed_parent_cannot_release_lock_held_by_its_live_migration_child(self):
        import subprocess
        import signal
        with tempfile.TemporaryDirectory(prefix='siteos-parent-death-') as directory:
            root = Path(directory)
            child_script = ('import os,time;from pathlib import Path;r=Path(os.environ["TEST_LOCK_ROOT"]);'
                            '(r/"child.pid").write_text(str(os.getpid()));deadline=time.monotonic()+10\n'
                            'while not (r/"release").exists() and time.monotonic()<deadline:time.sleep(.02)\n'
                            'os._exit(0)')
            script = ('import os,sys;from pathlib import Path;from pluginhost.generations import GenerationStore;'
                      'from pluginhost.child_process import run_child\n'
                      'with GenerationStore(os.environ["TEST_LOCK_ROOT"]).exclusive() as lock:\n'
                      ' run_child([sys.executable,"-c",os.environ["TEST_CHILD_SCRIPT"]],cwd=Path.cwd(),env=dict(os.environ),heartbeat=lambda:None,held_lock=lock)')
            environment = {**os.environ, 'TEST_LOCK_ROOT': directory, 'TEST_CHILD_SCRIPT': child_script,
                           'PYTHONPATH': str(Path(__file__).resolve().parents[2])}
            parent = subprocess.Popen([sys.executable, '-c', script], env=environment,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            child_pid = None
            try:
                deadline = time.monotonic() + 5
                while not (root / 'child.pid').exists() and parent.poll() is None and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue((root / 'child.pid').exists())
                child_pid = int((root / 'child.pid').read_text())
                parent.kill()
                parent.wait(timeout=3)
                from pluginhost.generations import InstallerBusy
                with self.assertRaises(InstallerBusy):
                    with GenerationStore(root).exclusive():
                        pass
                (root / 'release').touch()
                deadline = time.monotonic() + 5
                released = False
                while time.monotonic() < deadline:
                    try:
                        with GenerationStore(root).exclusive():
                            released = True
                        break
                    except InstallerBusy:
                        time.sleep(.02)
                self.assertTrue(released, 'Lock must release only after child exits')
            finally:
                if parent.poll() is None:
                    parent.kill()
                    parent.wait(timeout=3)
                if child_pid:
                    try:
                        os.kill(child_pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                parent.stdout.close()
                parent.stderr.close()

    @unittest.skipIf(os.name == 'nt', 'POSIX descendant cancellation contract')
    def test_cancellation_kills_term_resistant_descendant_after_leader_exits(self):
        import signal
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / 'descendant.pid'
            descendant = ('import os,signal,time;from pathlib import Path;'
                          'signal.signal(signal.SIGTERM,signal.SIG_IGN);'
                          'Path(' + repr(str(marker)) + ').write_text(str(os.getpid()));time.sleep(30)')
            leader = ('import subprocess,sys,time;subprocess.Popen([sys.executable,"-c",' + repr(descendant)
                      + '],close_fds=False);time.sleep(30)')
            started = time.monotonic()
            descendant_pid = None
            class CancelAfterDescendantReady(RuntimeError):
                pass
            def cancel_when_ready():
                if marker.exists():
                    raise CancelAfterDescendantReady()
            try:
                with self.assertRaises(CancelAfterDescendantReady):
                    self.execute(leader, timeout=8, heartbeat=cancel_when_ready)
                self.assertLess(time.monotonic() - started, 12)
                self.assertTrue(marker.exists())
                descendant_pid = int(marker.read_text())
                status = Path('/proc') / str(descendant_pid) / 'stat'
                if status.exists():
                    self.assertIn(status.read_text().rsplit(')', 1)[1].split()[0], ('Z', 'X'))
            finally:
                if descendant_pid:
                    try:
                        os.kill(descendant_pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
