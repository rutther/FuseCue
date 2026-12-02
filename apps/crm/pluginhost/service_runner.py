"""Tiny deployment-owned exec wrapper; no Django or plugin imports."""
import ctypes
import json
import os
import signal
import sys


def main():
    argv = json.loads(os.environ.pop('SITEOS_SERVICE_ARGV'))
    parent = int(os.environ.pop('SITEOS_SERVICE_PARENT'))
    if sys.platform.startswith('linux'):
        if ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGTERM) != 0:
            raise SystemExit(70)
        if os.getppid() != parent:
            raise SystemExit(70)
    os.execvpe(argv[0], argv, os.environ)


if __name__ == '__main__':
    main()
