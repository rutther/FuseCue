"""Run the installed V1 channel worker; never replay unknown delivery attempts."""
import json
import os
import signal
from threading import Event
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections
from service.channel_runtime import drain_once
from service.channel_webhooks import process_pending
from service.business_admission import MaintenanceUnavailable
from service.worker_diagnostics import report_exception


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true')
        parser.add_argument('--batch-size', type=int, default=25)
        parser.add_argument('--workspace', type=int)
        parser.add_argument('--poll-seconds', type=int, default=3)
        parser.add_argument('--ready-fd', type=int)

    def handle(self, *args, **options):
        if not 1 <= options['batch_size'] <= 100 or not 1 <= options['poll_seconds'] <= 60:
            raise CommandError('Worker batch/poll value is out of range.')
        if options['workspace'] is not None and options['workspace'] < 1:
            raise CommandError('Workspace must be a positive integer.')
        stopped = Event()
        previous = {}
        if not options['once']:
            for signum in (signal.SIGTERM, signal.SIGINT):
                previous[signum] = signal.signal(signum, lambda *_: stopped.set())
        try:
            if options['ready_fd'] is not None:
                from service.business_admission import admission_state
                if options['ready_fd'] < 3 or admission_state() is None:
                    raise CommandError('Worker database admission is unavailable.')
                os.write(options['ready_fd'], b'R')
                os.close(options['ready_fd'])
            while not stopped.is_set():
                close_old_connections()
                try:
                    try:
                        inbound = process_pending(batch_size=options['batch_size'], workspace_id=options['workspace'], stopped=stopped)
                    except MaintenanceUnavailable:
                        inbound = {'maintenance': 1}
                    counts = drain_once(batch_size=options['batch_size'], workspace_id=options['workspace'], stopped=stopped)
                except Exception as problem:
                    # Supervisor may restart the worker. Durable claims remain
                    # unknown/reconcilable; no customer or credential data in logs.
                    report_exception(problem)
                    raise CommandError('Conversation worker failed; inspect runtime health before restarting.') from None
                if counts or inbound or options['once']:
                    self.stdout.write(json.dumps({'delivery': counts, 'inbound': inbound}, sort_keys=True))
                if options['once']:
                    break
                stopped.wait(options['poll_seconds'])
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
