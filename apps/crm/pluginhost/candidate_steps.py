"""Installer-only new-process migration and health steps."""
from contextlib import contextmanager
import hashlib
import importlib
import os
from pathlib import Path
import stat
import uuid

from django.apps import apps
from django.conf import settings
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder

from .migration_protocol import MigrationRejected, normalize_inventory, persist_applied_migrations, validate_history
from .models import RuntimeGeneration
from .operations import Lease, _locked_lease

SCHEMA_LOCK = (1397314629, 1347179847)


def executor_lease():
    try:
        if os.environ.get('SITEOS_PLUGIN_EXECUTOR_CHILD') != '1':
            raise ValueError
        return Lease(uuid.UUID(os.environ['SITEOS_PLUGIN_OPERATION_ID']),
                     uuid.UUID(os.environ['SITEOS_PLUGIN_LEASE_TOKEN']),
                     int(os.environ['SITEOS_PLUGIN_LEASE_EPOCH']))
    except (ValueError, KeyError):
        raise MigrationRejected('缺少安装执行器上下文') from None


def require_candidate(lease, number, step):
    snapshot = settings.SITEOS_PLUGIN_SNAPSHOT
    if snapshot is None or snapshot.number != number or os.environ.get('SITEOS_PLUGIN_CANDIDATE_GENERATION') != str(number):
        raise MigrationRejected('必须使用指定代次的新候选进程')
    with transaction.atomic():
        _, operation = _locked_lease(lease)
        if operation.target_generation_id != number:
            raise MigrationRejected('操作不拥有此运行代次')
        generation = RuntimeGeneration.objects.get(pk=number)
        if (generation.manifest_sha256 != snapshot.manifest_sha256
                or generation.artifact_map != {b.plugin_id: b.package_sha256 for b in snapshot.bundles}):
            raise MigrationRejected('候选代码与持久记录不一致')
        required_phase = {'plan': 'staging', 'migrate': 'migrating', 'health': 'health'}[step]
        if operation.phase != required_phase:
            raise MigrationRejected('候选子进程步骤与原操作不一致')
    if os.name != 'nt':
        try:
            import fcntl
            descriptor = int(os.environ['SITEOS_PLUGIN_LOCK_FD'])
            expected = Path(settings.SITEOS_PLUGIN_ROOT) / '.installer.lock'
            actual = os.fstat(descriptor)
            named = expected.stat()
            if not stat.S_ISREG(actual.st_mode) or (actual.st_dev, actual.st_ino) != (named.st_dev, named.st_ino):
                raise ValueError
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, ValueError, KeyError):
            raise MigrationRejected('候选进程未继承部署锁') from None
    return snapshot, generation


def _owners(snapshot):
    owners = {}
    configurations = list(apps.get_app_configs())
    for bundle in snapshot.bundles:
        for entry in bundle.manifest['django_apps']:
            matches = [cfg for cfg in configurations
                       if cfg.__class__.__module__ + '.' + cfg.__class__.__qualname__ == entry]
            if len(matches) != 1 or matches[0].label in owners:
                raise MigrationRejected('插件应用入口未唯一注册')
            owners[matches[0].label] = bundle.plugin_id
    return owners


def candidate_inventory(snapshot, executor):
    owners = _owners(snapshot)
    inventory = {label: {'plugin_id': pid, 'files': {}} for label, pid in owners.items()}
    for label, name in executor.loader.disk_migrations:
        if label not in owners:
            continue
        module_name = executor.loader.migrations_module(label)[0]
        module = importlib.import_module(module_name + '.' + name)
        path = Path(module.__file__)
        if path.suffix != '.py' or not path.resolve().is_relative_to(snapshot.packages_dir.resolve()) or path.is_symlink():
            raise MigrationRejected('迁移代码不在已核验插件目录')
        inventory[label]['files'][name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return normalize_inventory(inventory)


def _execution_plan(executor, owners):
    executor.loader.check_consistent_history(connection)
    targets = executor.loader.graph.leaf_nodes()
    plan = executor.migration_plan(targets)
    if any(backwards or migration.app_label not in owners or not migration.atomic for migration, backwards in plan):
        raise MigrationRejected('候选含宿主未应用、反向或非原子迁移')
    return targets, plan


@contextmanager
def schema_lock():
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_try_advisory_lock(%s,%s)', SCHEMA_LOCK)
            if not cursor.fetchone()[0]:
                raise MigrationRejected('另一个迁移子进程仍持有数据库锁')
        try:
            yield
        finally:
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_advisory_unlock(%s,%s)', SCHEMA_LOCK)
    elif (connection.vendor == 'sqlite' and settings.DEBUG
          and getattr(settings, 'SITEOS_PLUGIN_SYNTHETIC_SQLITE', False)
          and connection.settings_dict['NAME'] != ':memory:'):
        # Explicit isolated developer fixture only; never a PG concurrency claim.
        yield
    else:
        raise MigrationRejected('正式安装需要PostgreSQL')


def run_candidate_step(lease, number, step):
    snapshot, generation = require_candidate(lease, number, step)
    with schema_lock():
        executor = MigrationExecutor(connection)
        inventory = candidate_inventory(snapshot, executor)
        validate_history(inventory, set(MigrationRecorder(connection).applied_migrations()),
                         can_adopt_planned=generation.migration_plan == inventory)
        targets, plan = _execution_plan(executor, inventory)
        if step == 'plan':
            return {'inventory': inventory, 'pending_count': len(plan)}
        if generation.migration_plan != inventory:
            raise MigrationRejected('候选迁移与已登记意图不一致')
        if step == 'migrate':
            executor.migrate(targets, plan=plan)
            applied = set(MigrationRecorder(connection).applied_migrations())
            persist_applied_migrations(lease, inventory, applied)
            # Permissions must be created in the candidate app registry too.
            from django.core.management.sql import emit_post_migrate_signal
            emit_post_migrate_signal(verbosity=0, interactive=False, db='default')
            return {'migration_count': len(plan)}
        if plan:
            raise MigrationRejected('候选仍有未应用迁移')
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
            if cursor.fetchone()[0] != 1:
                raise MigrationRejected('候选数据库不可用')
            tables = set(connection.introspection.table_names(cursor))
            for label in inventory:
                for model in apps.get_app_config(label).get_models():
                    if model._meta.proxy:
                        continue
                    table = model._meta.db_table
                    if table not in tables:
                        raise MigrationRejected('候选模型缺少数据表')
                    columns = {field.name for field in connection.introspection.get_table_description(cursor, table)}
                    if any(field.column not in columns for field in model._meta.local_concrete_fields):
                        raise MigrationRejected('候选模型与保留数据字段不兼容')
        return {'health': 'ok'}
