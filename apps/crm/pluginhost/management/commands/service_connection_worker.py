"""Run the selected existing token or Root-maintenance revocation queue."""
import json
import signal
from threading import Event
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections
from pluginhost.service_connections.worker import drain_revocations


class Command(BaseCommand):
    help = 'Process durable revocations; --maintenance-only selects Root grants. Never sends channel messages.'

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true')
        parser.add_argument('--batch-size', type=int, default=20)
        parser.add_argument('--maintenance-only', action='store_true',
                            help='Only retry existing Root maintenance revocations; no business OAuth or channel IO.')

    def handle(self, *args, **options):
        if not 1 <= options['batch_size'] <= 100:
            raise CommandError('批次应为1至100。')
        drainer=drain_revocations
        if options['maintenance_only']:
            from pluginhost.service_install.maintenance_revocations import drain_maintenance_revocations
            drainer=drain_maintenance_revocations
        stopped = Event()
        handlers = {signum: signal.signal(signum, lambda *_: stopped.set())
                    for signum in (signal.SIGTERM, signal.SIGINT)}
        try:
            while not stopped.is_set():
                close_old_connections()
                try:
                    result = drainer(limit=options['batch_size'], stopped=stopped.is_set)
                except Exception:
                    # Exception text may contain remote responses or DB DSNs.
                    if options['once']:
                        raise CommandError('撤销队列暂不可处理；任务保留，请核对部署配置和数据库。') from None
                    self.stderr.write('撤销队列暂不可处理；任务保留。')
                    stopped.wait(30)
                    continue
                if options['once'] or any(result.values()):
                    self.stdout.write(json.dumps(result))
                if options['once']:
                    break
                stopped.wait(1)
        finally:
            close_old_connections()
            for signum, handler in handlers.items():
                signal.signal(signum, handler)
