"""Bounded owned process-group shutdown shared by installer and supervisor."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


def _reap_group(process):
    process.poll()
    try:
        while os.waitpid(-process.pid, os.WNOHANG)[0]:
            pass
    except ChildProcessError:
        pass


def _live_group(group):
    if sys.platform.startswith('linux'):
        for entry in Path('/proc').iterdir():
            if not entry.name.isdigit():
                continue
            try:
                fields = (entry / 'stat').read_text().rsplit(')', 1)[1].split()
                if int(fields[2]) == group and fields[0] not in ('Z', 'X'):
                    return True
            except (FileNotFoundError, ProcessLookupError):
                continue
        return False
    try:
        os.killpg(group, 0)
        return True
    except ProcessLookupError:
        return False


def stop_process_group(process, *, grace=30):
    if process is None:
        return
    if os.name == 'nt':
        if process.poll() is None:
            subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=subprocess.CREATE_NO_WINDOW, timeout=5)
        process.wait(timeout=5)
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        _reap_group(process)
        if not _live_group(process.pid):
            break
        time.sleep(.05)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        _reap_group(process)
        if not _live_group(process.pid):
            # SIGKILL can make a worker a zombie before it is adoptable; reap
            # once more after the master has actually been collected.
            process.wait(timeout=3)
            _reap_group(process)
            return
        time.sleep(.02)
    raise RuntimeError('owned_process_group_did_not_stop')
