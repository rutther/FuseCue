"""Deployment-admin CLI; no secret command-line values or business Web route."""
import json
from pathlib import Path
from django.core.management.base import BaseCommand, CommandError
from tools.service_deployer.backup_state import MaintenanceStore
from tools.service_deployer.control_files import file_bytes
from tools.service_deployer.state import InstallStore
from service.backup import create_backup, restore_backup, enable_local_writes


class Command(BaseCommand):
    help = '受信部署身份的加密备份/空目标恢复；不会启动服务或自动恢复渠道发送。'

    def add_arguments(self, parser):
        parser.add_argument('action', choices=['create', 'restore', 'status', 'enable-local-writes'])
        parser.add_argument('--root', required=True, help='Selected private backup/maintenance data root')
        parser.add_argument('--key-file', help='Separate private 32-byte recovery key; never archived')
        parser.add_argument('--request-key')
        parser.add_argument('--operation-id')
        parser.add_argument('--expected-epoch', type=int, help='Required original maintenance epoch for local activation')
        parser.add_argument('--source')
        parser.add_argument('--max-bytes', type=int, default=10 * 1024**3)
        parser.add_argument('--recovery-material-file', help='Optional instance-specific private deployment-key JSON')

    def handle(self, *args, **options):
        try:
            if ((options['action'] == 'enable-local-writes' and options['expected_epoch'] is None)
                    or (options['action'] != 'enable-local-writes' and options['expected_epoch'] is not None)):
                raise ValueError('Local activation requires its explicit original epoch only')
            root = Path(options['root'])
            journal = MaintenanceStore(InstallStore(root / 'state'))
            action = options['action']
            if action == 'status':
                result = journal.get(options['operation_id'])
            elif action == 'enable-local-writes':
                result = enable_local_writes(journal, options['operation_id'], expected_epoch=options['expected_epoch'])
            else:
                key = file_bytes(options['key_file'], private=True, limit=32)
                common = {'max_bytes': options['max_bytes']}
                if action == 'create':
                    extra = json.loads(file_bytes(options['recovery_material_file'], private=True)) if options['recovery_material_file'] else None
                    result = create_backup(journal, key, root, options['request_key'], extra_keys=extra, **common)
                else:
                    result = restore_backup(journal, key, Path(options['source']), root, options['request_key'], **common)
            self.stdout.write(json.dumps(result))
        except Exception:
            raise CommandError('维护操作未完成；请按原操作标识核对私有状态，未输出密钥或连接信息。') from None
