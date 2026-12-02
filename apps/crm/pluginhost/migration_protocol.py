"""Frozen migration intent and applied source identity, retained on uninstall."""
import json
import re

from django.db import transaction

from .artifacts import BundleError, _identifier, canonical_json
from .lifecycle import _generation
from .models import PluginAppliedMigration
from .operations import _event, _locked_lease


class MigrationRejected(ValueError):
    pass


def normalize_inventory(inventory):
    if not isinstance(inventory, dict) or len(inventory) > 4096:
        raise MigrationRejected('迁移清单类型或数量无效')
    total = 0
    for label, value in inventory.items():
        if (not isinstance(label, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,99}', label)
                or not isinstance(value, dict) or set(value) != {'plugin_id', 'files'}):
            raise MigrationRejected('迁移应用声明无效')
        try:
            _identifier(value['plugin_id'])
        except BundleError:
            raise MigrationRejected('迁移插件归属无效') from None
        files = value['files']
        if not isinstance(files, dict):
            raise MigrationRejected('迁移文件声明无效')
        total += len(files)
        if total > 4096:
            raise MigrationRejected('迁移数量超出限制')
        for name, digest in files.items():
            if (not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,160}', name)
                    or not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)):
                raise MigrationRejected('迁移文件名或摘要无效')
    body = canonical_json(inventory)
    if len(body) > 512 * 1024:
        raise MigrationRejected('迁移清单总量超出限制')
    return json.loads(body)


def validate_history(inventory, applied, *, can_adopt_planned):
    inventory = normalize_inventory(inventory)
    known = {(row.app_label, row.name): row for row in PluginAppliedMigration.objects.filter(app_label__in=inventory)}
    for key, record in known.items():
        value = inventory[record.app_label]
        if record.plugin_id != value['plugin_id'] or key not in applied:
            raise MigrationRejected('已应用迁移的归属或数据库记录不一致')
        digest = value['files'].get(record.name)
        if digest is not None and digest != record.file_sha256:
            raise MigrationRejected('新包改写了已应用迁移')
        # Compatible old code may omit newer migrations, which remain recorded
        # in both Django's history and our sealed digest ledger. Never unapply.
    for label, name in applied:
        if label in inventory and (label, name) not in known:
            if not can_adopt_planned or name not in inventory[label]['files']:
                raise MigrationRejected('存在缺少本代次原始意图的未知迁移历史')


@transaction.atomic
def store_migration_plan(lease, inventory):
    _, operation = _locked_lease(lease)
    generation = _generation(operation)
    inventory = normalize_inventory(inventory)
    if operation.phase != 'staging' or generation.status != 'ready':
        raise MigrationRejected('运行目录未就绪，不能登记迁移意图')
    if {value['plugin_id'] for value in inventory.values()} != set(generation.artifact_map):
        raise MigrationRejected('迁移意图的插件归属不匹配')
    if generation.migration_plan is not None:
        if generation.migration_plan != inventory:
            raise MigrationRejected('已登记的迁移意图禁止替换')
        return
    generation.migration_plan = inventory
    generation.save(update_fields=['migration_plan'])
    _event(operation, 'migration_plan_recorded')


@transaction.atomic
def persist_applied_migrations(lease, inventory, applied):
    _, operation = _locked_lease(lease)
    generation = _generation(operation)
    inventory = normalize_inventory(inventory)
    if operation.phase != 'migrating' or generation.migration_plan != inventory:
        raise MigrationRejected('迁移结果缺少相同的原始意图')
    validate_history(inventory, applied, can_adopt_planned=True)
    known = set(PluginAppliedMigration.objects.filter(app_label__in=inventory).values_list('app_label', 'name'))
    pending = []
    for label, value in inventory.items():
        for name, digest in value['files'].items():
            if (label, name) in applied and (label, name) not in known:
                pending.append(PluginAppliedMigration(app_label=label, name=name, plugin_id=value['plugin_id'],
                                                      file_sha256=digest, first_generation=generation))
    PluginAppliedMigration.objects.bulk_create(pending, batch_size=100)
    if pending:
        _event(operation, 'migration_digests_recorded')
