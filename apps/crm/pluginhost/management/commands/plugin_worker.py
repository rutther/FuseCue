import os
import signal
import time
import uuid

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from pluginhost.executor import PluginExecutor
from pluginhost.models import PluginExecutorHeartbeat


class Command(BaseCommand):
    help = 'Run the real durable plugin installer, separate from request workers.'

    def add_arguments(self, parser):
        parser.add_argument('--socket', required=True)
        parser.add_argument('--once', action='store_true')

    def handle(self, *args, **options):
        if not getattr(settings, 'SITEOS_PLUGIN_CONTROL_PLANE_ONLY', False):
            raise CommandError('安装执行器必须在仅宿主的新进程中启动。')
        stopped = False
        def stop(*_):
            nonlocal stopped
            stopped = True
        handlers = {signum: signal.signal(signum, stop) for signum in (signal.SIGTERM, signal.SIGINT)}
        worker_id = 'installer-' + str(os.getpid()) + '-' + uuid.uuid4().hex[:12]
        executor = PluginExecutor(worker_id=worker_id, socket_path=options['socket'], cancelled=lambda: stopped)
        try:
            while not stopped:
                try:
                    worked = executor.run_once()
                except Exception:
                    # Safe status only: no child output, credentials, lease or
                    # package traceback enters the public operation log.
                    PluginExecutorHeartbeat.objects.filter(pk='deployment', worker_id=worker_id).update(
                        mode='draining', last_seen=timezone.now())
                    worked = False
                if options['once']:
                    break
                if not worked:
                    time.sleep(1)
        finally:
            PluginExecutorHeartbeat.objects.filter(pk='deployment', worker_id=worker_id).update(mode='draining', last_seen=timezone.now())
            for signum, handler in handlers.items():
                signal.signal(signum, handler)
