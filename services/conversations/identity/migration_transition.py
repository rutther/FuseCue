"""Django atomic expansion using the original fenced owner connection.

The target source/plan is authenticated by the deployment controller before
this fixed command runs. This adapter never accepts user SQL or fakes history.
Online copying must already be complete; finalization only checks it in the
same transaction as the receipt. Non-atomic migration remains a separate path.
"""
from django.db import transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.db import migrations,models
from django.conf import settings
import inspect
from pathlib import Path

from identity.install_review import inspect_lineage


SCALAR_FIELDS=frozenset((models.CharField,models.TextField,models.IntegerField,models.BigIntegerField,
    models.SmallIntegerField,models.BooleanField,models.DateField,models.DateTimeField,models.TimeField,
    models.DurationField,models.FloatField,models.DecimalField,models.UUIDField,models.BinaryField,models.JSONField))


def validate_atomic_expansion(planned):
    """Initial B phase: nullable scalar expansion and signed data code.

    Index/constraint-bearing and non-atomic steps need their own exact physical
    observers. They remain next-phase work, not silently certified by columns.
    This is operation admission, not a sandbox for trusted publisher Python.
    """
    for migration,backwards in planned:
        if backwards or migration.atomic is not True:
            raise ValueError('当前原子扩展路径不能执行回退或非事务迁移。')
        for operation in migration.operations:
            if type(operation) is migrations.AddField:
                field=operation.field
                if (type(field) not in SCALAR_FIELDS or not field.null or field.primary_key or field.unique or field.db_index
                        or field.is_relation or field.has_default() or field.db_default is not models.NOT_PROVIDED
                        or getattr(field,'db_collation',None) is not None):
                    raise ValueError('扩展字段不满足兼容新增合同。')
            elif type(operation) is not migrations.RunPython:
                raise ValueError('扩展路径含尚无物理观察合同的操作类型。')


class DjangoMigrationTransition:
    def __init__(self,connection,driver,plan,*,envelope=None):
        if (connection.vendor!='postgresql' or not connection.get_autocommit()
                or connection.in_atomic_block or connection.connection is not driver.connection):
            raise ValueError('迁移需要原独立Django/PG会话。')
        self.connection,self.driver,self.plan=connection,driver,plan
        self.online=plan.get('schema_version')==2 and plan.get('phase')=='online-copy'
        self.copies=()
        if self.online:
            from tools.service_deployer.migration_plan import MigrationTransition,load_migration_plan,online_copy_specs
            from tools.service_deployer.online_copy import PostgresOnlineCopy
            if (not isinstance(envelope,MigrationTransition) or envelope.transition!=driver.transition
                    or load_migration_plan(settings.BASE_DIR,envelope)!=plan):
                raise ValueError('在线最终事务缺少原签名计划和转换绑定。')
            self.copies=tuple(PostgresOnlineCopy(driver.connection,spec)
                for spec in online_copy_specs(settings.BASE_DIR,envelope))

    def _graph(self):
        executor=MigrationExecutor(self.connection)
        loader=executor.loader
        loader.check_consistent_history(self.connection)
        if loader.replacements or set(loader.graph.leaf_nodes())!={tuple(v) for v in self.plan['target_nodes']}:
            raise ValueError('目标迁移图与批准计划不同。')
        def history(key):
            return {node for target in self.plan[key] for node in loader.graph.forwards_plan(tuple(target))}
        source,target=history('source_nodes'),history('target_nodes')
        if (source!=target if self.online else not source<target):
            raise ValueError('在线复制必须保持原迁移图，扩展必须保留全部原迁移。')
        root=Path(settings.BASE_DIR).resolve()
        def owned_files(nodes):
            result=set()
            for node in nodes:
                path=Path(inspect.getfile(type(loader.disk_migrations[node]))).resolve()
                if path.is_relative_to(root):result.add(path.relative_to(root).as_posix())
            return result
        # Distributions also retain the original in-process plugin migrations;
        # the standalone service selects domain_migrations via MIGRATION_MODULES.
        # Inactive source files still need checksums, but are not applied nodes.
        new_active=owned_files(target)-owned_files(source)
        expected_source=set(self.plan['migration_files'])-new_active
        if expected_source!=set(self.plan['source_migration_files']):
            raise ValueError('原迁移图的源码校验和清单不完整。')
        return executor,source,target

    def _check(self,raw,*,target):
        if raw is not self.driver.connection or self.connection.connection is not raw:
            raise ValueError('迁移数据库会话已变化。')
        _,before,after=self._graph()
        applied=set(MigrationRecorder(self.connection).applied_migrations())
        if applied!=(after if target else before):
            raise ValueError('实际已应用迁移与源/目标图不一致。')
        proof=inspect_lineage(self.connection)
        if proof.get('physical_footprint_checked') is not True or target and proof.get('migrations_complete') is not True:
            raise ValueError('实际物理结构尚未通过核对。')
        return self.driver.transition.schema_hash

    def validate(self,raw):
        with self.connection.execute_wrapper(self.driver.fence.guard):
            head=raw.execute('SELECT release_digest,epoch FROM siteos_deployment.install_fence WHERE id=1').fetchone()
            t=self.driver.transition
            if head==(t.from_release,t.from_epoch):return self._check(raw,target=False)
            if head==(t.to_release,t.to_epoch):return self._check(raw,target=True)
            raise ValueError('迁移观察不在批准前后代次。')

    def validate_target(self,raw):
        with self.connection.execute_wrapper(self.driver.fence.guard):
            return self._check(raw,target=True)

    def _prepare(self,raw):
        fence=self.driver.fence
        fence._active_pid=raw.info.backend_pid
        try:
            with self.connection.execute_wrapper(fence.guard):
                self._check(raw,target=False)
                if self.online:
                    for copier in self.copies:copier.verify_complete_locked()
                    self._check(raw,target=True)
                    return
                executor,_,_=self._graph()
                targets=[tuple(v) for v in self.plan['target_nodes']]
                planned=executor.migration_plan(targets)
                validate_atomic_expansion(planned)
                executor.migrate(targets,plan=planned,fake=False,fake_initial=False)
                self._check(raw,target=True)
        finally:
            fence._active_pid=None

    def apply(self):
        # Acquire the real PG session lock while still in autocommit, then let
        # Django own the transaction so nested migration atomic blocks use
        # savepoints rather than accidentally ending the outer raw transaction.
        with self.driver.fence._locked(),transaction.atomic(using=self.connection.alias):
            # Psycopg activates Django's transaction on its first SQL statement.
            # Keep the shared primitive's strict INTRANS and lock requirements.
            self.driver.connection.execute("SET LOCAL lock_timeout='2s'")
            return self.driver._apply_locked(validate_schema=self.validate_target,prepare_schema=self._prepare)

    def inspect(self):return self.driver.inspect(validate_schema=self.validate)

    def inspect_state(self):return self.driver.inspect_state(validate_schema=self.validate)
