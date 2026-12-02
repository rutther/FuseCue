"""Bounded, cancellable installer subprocesses; never log child output."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import threading
import time

from .artifacts import BundleError, _object
from .processes import stop_process_group


class ChildFailure(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _stop(process):
    stop_process_group(process, grace=2)


def run_child(argv, *, cwd, env, heartbeat, held_lock=None, timeout=180, output_limit=512*1024):
    """Run a fixed server-owned command and return its one JSON protocol object.

    POSIX migration children inherit the same flock file description, keeping
    the lock after an abruptly killed parent. Normal cancellation waits for the
    owned process group before the caller may release its own lock. This is
    lifecycle coordination for trusted code, not a sandbox.
    """
    if (not isinstance(argv, (tuple, list)) or not 1 <= len(argv) <= 64
            or any(not isinstance(value, str) or len(value) > 4096 for value in argv)
            or not .1 <= timeout <= 3600 or not 1024 <= output_limit <= 1024*1024):
        raise ChildFailure('invalid_command')
    directory = Path(cwd)
    if not directory.is_absolute() or not directory.is_dir():
        raise ChildFailure('invalid_command')
    environment = dict(env)
    environment['PYTHONDONTWRITEBYTECODE'] = '1'
    options = {'close_fds': True}
    if os.name == 'nt':
        options['creationflags'] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options['start_new_session'] = True
        if held_lock is not None:
            held_lock.require(held_lock.root)
            options['pass_fds'] = (held_lock.descriptor,)
            environment['SITEOS_PLUGIN_LOCK_FD'] = str(held_lock.descriptor)
            environment['SITEOS_PLUGIN_LOCK_PATH'] = str(held_lock.root / '.installer.lock')
    heartbeat()
    process = subprocess.Popen(argv, cwd=directory, env=environment, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
    count = 0
    output = bytearray()
    guard = threading.Lock()
    exceeded = threading.Event()

    def read(stream, capture):
        nonlocal count
        try:
            while chunk := os.read(stream.fileno(), 4096):
                with guard:
                    count += len(chunk)
                    if count > output_limit:
                        exceeded.set()
                    elif capture:
                        output.extend(chunk)
        except OSError:
            exceeded.set()

    readers = [threading.Thread(target=read, args=(process.stdout, True), daemon=True),
               threading.Thread(target=read, args=(process.stderr, False), daemon=True)]
    for reader in readers:
        reader.start()
    started = time.monotonic()
    next_heartbeat = started + min(10, timeout / 3)
    try:
        while process.poll() is None:
            now = time.monotonic()
            if exceeded.is_set():
                raise ChildFailure('output_limit')
            if now - started > timeout:
                raise ChildFailure('child_timeout')
            if now >= next_heartbeat:
                heartbeat()
                next_heartbeat = now + min(10, timeout / 3)
            try:
                process.wait(timeout=.05)
            except subprocess.TimeoutExpired:
                pass
        for reader in readers:
            reader.join(timeout=2)
        if any(reader.is_alive() for reader in readers):
            raise ChildFailure('child_stream_open')
        if exceeded.is_set():
            raise ChildFailure('output_limit')
        if process.returncode != 0:
            raise ChildFailure('child_failed')
        heartbeat()
        try:
            result = _object(bytes(output), '执行器响应')
        except BundleError:
            raise ChildFailure('invalid_result') from None
        if type(result.get('protocol')) is not int or result['protocol'] != 1 or result.get('ok') is not True:
            raise ChildFailure('invalid_result')
        return result
    except BaseException:
        _stop(process)
        raise
    finally:
        for reader in readers:
            reader.join(timeout=2)
        process.stdout.close()
        process.stderr.close()
