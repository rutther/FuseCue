from django.core.management.base import BaseCommand, CommandError

from pluginhost.runtime_service import ServiceConfig
from pluginhost.supervisor import RuntimeSupervisor


class Command(BaseCommand):
    help = 'Run the deployment-owned plugin service supervisor (host-only Linux process).'

    def add_arguments(self, parser):
        parser.add_argument('--config', required=True)

    def handle(self, *args, **options):
        try:
            RuntimeSupervisor(ServiceConfig.load(options['config'])).serve()
        except Exception:
            raise CommandError('插件运行监督进程已停止；请核对部署配置和恢复记录。') from None
