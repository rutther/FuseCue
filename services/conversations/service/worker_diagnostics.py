"""Bounded metadata-only worker diagnostics, outside customer attachment storage."""
from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import stat
import tempfile

CATEGORIES = frozenset(('OperationalError', 'InterfaceError', 'IntegrityError', 'DatabaseError',
    'TimeoutError', 'OSError', 'PermissionError', 'FileNotFoundError', 'ValueError', 'TypeError',
    'RuntimeError', 'ImportError', 'ModuleNotFoundError', 'ImproperlyConfigured', 'CommandError',
    'SystemExit', 'KeyboardInterrupt', 'UnexpectedError', 'Terminated', 'ProcessExit', 'ReadinessFailed'))
EVENTS = frozenset(('startup_failed', 'spawn_failed', 'worker_failed', 'worker_stopped'))
_writer = None


def category(exception):
    name = type(exception).__name__
    return name if name in CATEGORIES else 'UnexpectedError'


def set_writer(fd):
    global _writer
    _writer = fd


def report_exception(exception):
    if _writer is not None:
        try:
            os.write(_writer, (json.dumps({'category': category(exception)})+'\n').encode('ascii'))
        except OSError:
            pass  # Reporting cannot hide or change the original worker failure.


class DiagnosticLog:
    def __init__(self, *, root=None):
        root = root or Path(tempfile.gettempdir())/'siteos-worker-diagnostics'
        root.mkdir(mode=0o700, parents=False, exist_ok=True)
        info = root.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077
                or (hasattr(os, 'getuid') and info.st_uid != os.getuid())):
            raise PermissionError('Worker diagnostic directory is not private.')
        self.path = root/'worker.jsonl'
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o077
                    or (hasattr(os, 'getuid') and info.st_uid != os.getuid())):
                raise PermissionError('Worker diagnostic file is not private.')
        finally:
            os.close(fd)
        self.handler = PrivateRotatingHandler(self.path, maxBytes=65536, backupCount=2, encoding='utf-8')
        self.handler.setFormatter(logging.Formatter('%(message)s'))

    def record(self, *, event, correlation, exit_code, category):
        if (event not in EVENTS or category not in CATEGORIES or not re.fullmatch('[a-f0-9]{32}', correlation)
                or (exit_code is not None and (type(exit_code) is not int or not -255 <= exit_code <= 255))):
            raise ValueError('Invalid diagnostic metadata.')
        value = {'v': 1, 'at': datetime.now(timezone.utc).isoformat(), 'event': event,
            'correlation': correlation, 'exit_code': exit_code, 'category': category}
        self.handler.emit(logging.LogRecord('siteos.worker', logging.ERROR, '', 0,
            json.dumps(value, sort_keys=True), (), None))
        return value

    def close(self):
        self.handler.close()


class PrivateRotatingHandler(RotatingFileHandler):
    def _open(self):
        # The standard handler re-creates a rotated file with the process umask.
        # Keep every generation private so a subsequent master can validate it.
        fd = os.open(self.baseFilename, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        return os.fdopen(fd, 'a', encoding=self.encoding, errors=self.errors)
