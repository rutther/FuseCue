"""Automatic per-service DB provisioning on an already available PG server."""
from .postgres import PostgresProvisioner
from .process_backend import ProcessServiceBackend, BackendError


class PostgresDatabaseBackend(ProcessServiceBackend):
    def __init__(self, *, admin_connection, cluster_id, vault, service_environment, initialization,storage=None):
        super().__init__(runtime_environment=service_environment, migration_environment=service_environment,
                         initialization=initialization,vault=vault,storage=storage)
        self.provisioner = PostgresProvisioner(admin_connection, cluster_id, vault)
        self.provisioned = None

    def provision(self, operation, release):
        if operation['plan'].get('database_mode') != 'provisioned':
            raise BackendError('数据库创建适配器的计划类型不匹配。')
        values = self.provisioner.prepare(operation['id'], operation['plan']['instance_id'])
        self.provisioned = values
        common = {'CONVERSATIONS_DB_NAME': values['database'],
                  'CONVERSATIONS_DB_HOST': str(self.provisioner.admin.get('host', '127.0.0.1')),
                  'CONVERSATIONS_DB_PORT': str(self.provisioner.admin.get('port', 5432))}
        # Trust policy may be shared; the administrator's client certificate
        # and private key must never become service credentials. Deployments
        # requiring client certificates supply distinct service credentials.
        for option in ('sslmode', 'sslrootcert'):
            if option in self.provisioner.admin:
                common['CONVERSATIONS_DB_' + option.upper()] = str(self.provisioner.admin[option])
        self.runtime_environment.update(common, CONVERSATIONS_DB_USER=values['runtime'], CONVERSATIONS_DB_PASSWORD=values['runtime_password'])
        self.migration_environment.update(common, CONVERSATIONS_DB_USER=values['migrator'], CONVERSATIONS_DB_PASSWORD=values['migrator_password'])
        super().provision({**operation, 'plan': {**operation['plan'], 'database_mode': 'external'}}, release)
