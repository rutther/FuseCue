"""Read-only installation footprint checks, never recovery authorization.

The caller must verify the signed release, resource ownership and original
private parameters. Only inspect_installation holds the real PG session fence;
the helpers are separated for source tests and do not imply PostgreSQL proof.
"""
import hashlib
import json

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder

from identity.models import Membership, ServiceInstallation, Workspace


class InstallationReviewError(ValueError):
    pass


def inspect_lineage(connection):
    """Require a dependency-closed known history and its exact table/column footprint.

    This does not certify arbitrary migration SQL or all possible data/constraint
    corruption. Unrecorded non-atomic partial DDL is refused, never faked/applied.
    """
    try:
        recorder = MigrationRecorder(connection)
        applied = set(recorder.applied_migrations())
        loader = MigrationLoader(connection)
        if not applied <= set(loader.disk_migrations):
            raise ValueError('Unknown migration')
        loader.check_consistent_history(connection)
        # This release has no squashed migrations. Refuse ambiguous replacements
        # rather than guessing how their physical state was produced.
        if loader.replacements:
            raise ValueError('Replacement migrations require an explicit contract')
        state = loader.project_state(nodes=sorted(applied), at_end=True)
        expected = {'django_migrations': {'id', 'app', 'name', 'applied'}} if recorder.has_table() else {}
        fields = {}
        for model in state.apps.get_models(include_auto_created=True):
            if not model._meta.can_migrate(connection):
                continue
            table = model._meta.db_table
            concrete = list(model._meta.local_fields)
            expected[table] = {field.column for field in concrete}
            fields[table] = concrete
        with connection.cursor() as cursor:
            tables = connection.introspection.get_table_list(cursor)
            if ({item.name for item in tables} != set(expected)
                    or any(item.type != 't' for item in tables)):
                raise ValueError('Unrecorded or missing physical tables')
            for table, columns in expected.items():
                description = connection.introspection.get_table_description(cursor, table)
                if {item.name for item in description} != columns:
                    raise ValueError('Incomplete physical columns')
            if connection.vendor == 'postgresql':
                cursor.execute("""SELECT c.relname, c.relkind, pg_get_userbyid(c.relowner)=current_user,
                    c.relpersistence, c.relrowsecurity FROM pg_class c
                    JOIN pg_namespace n ON n.oid=c.relnamespace
                    WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','f')""")
                physical = cursor.fetchall()
                if (len(physical) != len(expected) or any(
                        name not in expected or (kind, owned, persistence, rls) != ('r', True, 'p', False)
                        for name, kind, owned, persistence, rls in physical)):
                    raise ValueError('Changed physical ownership')
                cursor.execute("""SELECT EXISTS(SELECT 1 FROM pg_trigger t
                    JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace
                    WHERE n.nspname='public' AND NOT t.tgisinternal)""")
                if cursor.fetchone()[0]:
                    raise ValueError('Unapproved trigger')
                for table, columns in fields.items():
                    cursor.execute("""SELECT a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull
                        FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
                        JOIN pg_namespace n ON n.oid=c.relnamespace
                        WHERE n.nspname='public' AND c.relname=%s AND a.attnum>0 AND NOT a.attisdropped""", [table])
                    actual = {name: (_type_name(kind), required) for name, kind, required in cursor.fetchall()}
                    wanted = {field.column: (_type_name(field.db_type(connection)), not field.null) for field in columns}
                    if actual != wanted:
                        raise ValueError('Changed physical types or nullability')
        digest = hashlib.sha256(json.dumps(sorted(applied), separators=(',', ':')).encode()).hexdigest()
        return {'applied_count': len(applied), 'history_digest': digest,
                'migrations_complete': set(loader.graph.leaf_nodes()) <= applied,
                'physical_footprint_checked': True}
    except Exception:
        raise InstallationReviewError('数据库迁移历史、物理结构或归属不匹配；未修改或接管。') from None


def _type_name(value):
    return str(value).lower().replace('varchar', 'character varying').replace(' ', '')


def inspect_initialization(connection, identity, initialization):
    """Compare the original nonsecret receipt and admin link, not the password.

    Password changes must not cause a reset. No receipt plus any user/workspace
    is foreign; an absent identity table is valid only before that migration.
    """
    try:
        alias = connection.alias
        tables = set(connection.introspection.table_names())
        required = {ServiceInstallation._meta.db_table, Workspace._meta.db_table,
                    Membership._meta.db_table, get_user_model()._meta.db_table}
        present = required & tables
        if present != required:
            if present:
                # A migration prefix can contain auth/workspace before the
                # receipt model; all existing identity rows must remain empty.
                for model in (get_user_model(), Workspace, Membership, ServiceInstallation):
                    if model._meta.db_table in present and model.objects.using(alias).exists():
                        raise ValueError('Identity predates receipt')
            return {'state': 'not_initialized'}
        rows = list(ServiceInstallation.objects.using(alias).all()[:2])
        if not rows:
            if get_user_model().objects.using(alias).exists() or Workspace.objects.using(alias).exists():
                raise ValueError('Unowned identities')
            return {'state': 'not_initialized'}
        fingerprint = hashlib.sha256(json.dumps({**identity, **{
            key: value for key, value in initialization.items() if key != 'password'}},
            sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()
        row = rows[0]
        if (len(rows) != 1 or row.pk != 1 or str(row.operation_id) != identity['operation_id']
                or row.instance_id != identity['instance_id'] or row.release_digest != identity['release_digest']
                or row.fingerprint != fingerprint):
            raise ValueError('Foreign initializer receipt')
        workspace = Workspace.objects.using(alias).get(pk=row.workspace_id)
        user = get_user_model().objects.using(alias).get(username=initialization['username'])
        if (workspace.slug != initialization['workspace_slug']
                or workspace.name != initialization['workspace_name'].strip() or not workspace.enabled
                or not user.is_active or not user.is_staff or user.is_superuser
                or not Membership.objects.using(alias).filter(workspace=workspace, user=user,
                                                               role='admin', enabled=True).exists()):
            raise ValueError('Changed initializer relationships')
        return {'state': 'initialized'}
    except Exception:
        raise InstallationReviewError('原安装身份或初始化记录不匹配；未覆盖账号或工作区。') from None


def inspect_installation(connection, fence, epoch, identity, initialization):
    if connection.vendor != 'postgresql' or not connection.get_autocommit():
        raise InstallationReviewError('恢复核对要求独立PG管理会话。')
    with fence.step(epoch), connection.execute_wrapper(fence.guard):
        with transaction.atomic(using=connection.alias):
            with connection.cursor() as cursor:
                cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            lineage = inspect_lineage(connection)
            initializer = inspect_initialization(connection, identity, initialization)
    return {**lineage, 'initialization': initializer, 'epoch': epoch,
            'recovery_authorized': False}
