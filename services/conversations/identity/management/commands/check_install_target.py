"""Read-only refusal of any populated target before fresh-install migrations."""
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, DatabaseError


class Command(BaseCommand):
    help = 'Require an empty, dedicated database before a fresh installation.'

    def handle(self, **options):
        try:
            with connection.cursor() as cursor:
                if connection.vendor == 'postgresql':
                    cursor.execute("SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_tables WHERE schemaname <> 'information_schema' AND schemaname NOT LIKE 'pg_%')")
                    occupied = cursor.fetchone()[0]
                else:
                    occupied = bool(connection.introspection.table_names(cursor))
            if occupied:
                raise CommandError('目标数据库已有表，拒绝执行全新安装迁移。请使用明确的升级或恢复流程。')
        except DatabaseError:
            raise CommandError('无法验证目标数据库；未执行任何迁移。') from None
        self.stdout.write('Empty dedicated database verified.')
