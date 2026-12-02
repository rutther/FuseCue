"""Linux child entry: an abruptly lost service master cannot leave an orphan sender."""
import argparse
import ctypes
import os
import signal


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--parent-pid', type=int, required=True)
    parser.add_argument('--ready-fd', type=int, required=True)
    parser.add_argument('--diagnostic-fd', type=int)
    args = parser.parse_args()
    from .worker_diagnostics import set_writer, report_exception
    set_writer(args.diagnostic_fd)
    # Gunicorn is legitimately PID 1 in the standalone Docker runtime.
    if args.parent_pid < 1 or args.ready_fd < 3 or os.getppid() != args.parent_pid:
        raise SystemExit('Runtime parent identity mismatch.')
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGTERM, 0, 0, 0) != 0 or os.getppid() != args.parent_pid:
        raise SystemExit('Unable to bind worker lifetime to service master.')
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'service.settings')
    from django.core.management import execute_from_command_line
    try:
        execute_from_command_line(['manage.py', 'conversation_worker', '--ready-fd', str(args.ready_fd)])
    except BaseException as problem:
        report_exception(problem)
        raise


if __name__ == '__main__':
    main()
