"""Provision a dedicated database and least-privilege roles on a trusted PG cluster.

Does not provision the cluster's engine/disk/container. Admin connection is
deployment-side configuration, never copied to the service runtime environment.
"""
import hashlib
import hmac
import re
import secrets
import uuid
import psycopg
from psycopg import sql
from .postgres_credentials import postgres_credentials


class ProvisionError(ValueError):
    pass


class PostgresProvisioner:
    def __init__(self, admin_connection, cluster_id, vault):
        if not re.fullmatch('[A-Za-z0-9_-]{1,80}', cluster_id):
            raise ProvisionError('数据库服务标识无效。')
        self.admin, self.cluster_id, self.vault = dict(admin_connection), cluster_id, vault

    def inspect(self,operation_id,instance_id):
        """Read existing ownership and connections, never provision or terminate.

        This sample is not an execution fence: another connection can arrive
        later. The recovery coordinator must still exclude old jobs, acquire
        its lease and establish the database epoch before resuming any SQL.
        """
        try:
            operation=uuid.UUID(str(operation_id))
            if not isinstance(instance_id,str) or not re.fullmatch('[A-Za-z0-9._-]{1,100}',instance_id):
                raise ValueError('Invalid instance')
            parent=self.vault
            class ExistingSecrets:
                key=parent.key
                def get_or_create(self,label,factory):
                    value=parent.get(label)
                    if value is None:raise ValueError('Missing original credentials')
                    return value
            values=postgres_credentials(ExistingSecrets(),self.cluster_id,operation,instance_id)
        except (ValueError,TypeError,AttributeError):
            raise ProvisionError('原数据库操作、实例或凭据不匹配，不会重新生成秘密。') from None
        lock=int.from_bytes(hashlib.sha256(f'{self.cluster_id}:{operation}'.encode()).digest()[:8],'big',signed=True)
        try:
            with psycopg.connect(**{'connect_timeout':10,**self.admin},autocommit=True) as admin:
                locked=False
                try:
                    with admin.transaction():
                        admin.execute('SET TRANSACTION READ ONLY')
                        admin.execute("SET LOCAL statement_timeout='3000ms'")
                        admin.execute("SET LOCAL lock_timeout='1000ms'")
                        locked=admin.execute('SELECT pg_try_advisory_lock(%s)',(lock,)).fetchone()[0]
                        if not locked:
                            return {'ownership':'busy','database':values['database'],'quiescent':False,'sessions':[],
                                    'provision_lock_available':False,'recovery_authorized':False}
                        roles=admin.execute("""SELECT r.rolname,r.rolsuper,r.rolcreatedb,r.rolcreaterole,r.rolcanlogin,
                            r.rolreplication,r.rolbypassrls,r.rolconnlimit,shobj_description(r.oid,'pg_authid'),
                            EXISTS(SELECT 1 FROM pg_auth_members m WHERE m.member=r.oid)
                            FROM pg_roles r WHERE r.rolname=ANY(%s) ORDER BY r.rolname""",
                            ([values['migrator'],values['runtime']],)).fetchall()
                        expected={values['migrator']:4,values['runtime']:20};found=set()
                        for row in roles:
                            if (len(row)!=10 or row[0] not in expected or row[0] in found
                                    or row[1:7]!=(False,False,False,True,False,False)
                                    or row[7]!=expected[row[0]] or row[8]!=values['marker'] or row[9] is not False):
                                raise ProvisionError('数据库角色归属或最小权限已变化，拒绝接管。')
                            found.add(row[0])
                        database=admin.execute("""SELECT pg_get_userbyid(datdba),shobj_description(oid,'pg_database'),
                            datistemplate,datallowconn FROM pg_database WHERE datname=%s""",(values['database'],)).fetchone()
                        if database and (database[0]!=values['migrator'] or found!=set(expected)
                                or database[1] not in (None,values['marker']) or database[2:]!=(False,True)):
                            raise ProvisionError('数据库归属或连接配置与原安装不一致。')
                        ownership=('owned' if database and database[1]==values['marker'] else
                                   'partial' if database or roles else 'absent')
                        tracked=admin.execute("SELECT current_setting('track_activities')='on'").fetchone()[0]
                        if tracked is not True:raise ProvisionError('无法可靠核对数据库执行状态。')
                        sessions=admin.execute("""SELECT pid,usename,state,xact_start IS NOT NULL
                            FROM pg_stat_activity WHERE datname=%s AND pid<>pg_backend_pid()
                            ORDER BY pid LIMIT 129""",(values['database'],)).fetchall()
                        if len(sessions)>128:raise ProvisionError('目标数据库连接超出可核对范围。')
                        public=[]
                        for pid,role,state,transaction_open in sessions:
                            if (type(pid) is not int or pid<=0 or type(transaction_open) is not bool
                                    or state not in ('active','idle','idle in transaction','idle in transaction (aborted)',
                                                     'fastpath function call','disabled')):
                                raise ProvisionError('数据库连接状态不明确，不能视为已停止。')
                            public.append({'pid':pid,'role':next((key for key in ('migrator','runtime') if values[key]==role),'other'),
                                           'state':state,'transaction_open':transaction_open})
                        return {'ownership':ownership,'database':values['database'],'quiescent':ownership=='owned' and not public,
                                'sessions':public,'provision_lock_available':True,'recovery_authorized':False}
                finally:
                    if locked:admin.execute('SELECT pg_advisory_unlock(%s)',(lock,))
        except psycopg.Error:
            raise ProvisionError('数据库只读核对未完成，未修改角色、数据或终止连接。') from None

    def prepare(self, operation_id, instance_id):
        try:
            operation = uuid.UUID(str(operation_id))
            if not isinstance(instance_id, str) or not re.fullmatch('[A-Za-z0-9._-]{1,100}', instance_id):
                raise ValueError('Invalid instance')
        except (ValueError, TypeError):
            raise ProvisionError('数据库安装操作或实例标识无效。') from None
        try:
            values = postgres_credentials(self.vault, self.cluster_id, operation, instance_id)
        except ValueError:
            raise ProvisionError('已保存凭据属于不同实例。') from None
        try:
            with psycopg.connect(**{'connect_timeout': 10, **self.admin}, autocommit=True) as admin:
                lock = int.from_bytes(hashlib.sha256(f'{self.cluster_id}:{operation}'.encode()).digest()[:8], 'big', signed=True)
                admin.execute('SELECT pg_advisory_lock(%s)', (lock,))
                try:
                    self._roles_and_database(admin, values)
                finally:
                    admin.execute('SELECT pg_advisory_unlock(%s)', (lock,))
            migrate = {key: value for key, value in self.admin.items() if key in {'host', 'port', 'sslmode', 'sslrootcert', 'sslcert', 'sslkey'}}
            migrate.update(dbname=values['database'], user=values['migrator'], password=values['migrator_password'])
            with psycopg.connect(**migrate, autocommit=True, connect_timeout=10) as db:
                with db.transaction():
                    db.execute('REVOKE ALL ON SCHEMA public FROM PUBLIC')
                    db.execute(sql.SQL('GRANT USAGE ON SCHEMA public TO {}').format(sql.Identifier(values['runtime'])))
                    db.execute(sql.SQL('ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {}').format(sql.Identifier(values['runtime'])))
                    db.execute(sql.SQL('ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO {}').format(sql.Identifier(values['runtime'])))
            return values
        except psycopg.Error:
            raise ProvisionError('独立数据库准备失败，请核对部署权限、归属和连接条件。') from None

    def _roles_and_database(self, db, values):
        roles = [('migrator', 'migrator_password', 4), ('runtime', 'runtime_password', 20)]
        existing = {}
        for key, password, limit in roles:
            row = db.execute("SELECT r.oid,r.rolsuper,r.rolcreatedb,r.rolcreaterole,r.rolcanlogin,r.rolreplication,r.rolbypassrls,shobj_description(r.oid,'pg_authid') FROM pg_roles r WHERE rolname=%s", (values[key],)).fetchone()
            if row and (row[1:4] != (False, False, False) or not row[4] or row[5] or row[6] or row[7] != values['marker']):
                raise ProvisionError('同名数据库账号不属于此次部署，拒绝修改。')
            existing[key] = row
        database = db.execute("SELECT pg_get_userbyid(datdba),shobj_description(oid,'pg_database') FROM pg_database WHERE datname=%s", (values['database'],)).fetchone()
        if database and (database[0] != values['migrator'] or not existing['migrator'] or database[1] not in (None, values['marker'])):
            raise ProvisionError('同名数据库不属于此次部署，拒绝修改。')
        with db.transaction():
            for key, password, limit in roles:
                if not existing[key]:
                    db.execute(sql.SQL('CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT {} PASSWORD {}').format(
                        sql.Identifier(values[key]), sql.Literal(limit), sql.Literal(values[password])))
                    db.execute(sql.SQL('COMMENT ON ROLE {} IS {}').format(sql.Identifier(values[key]), sql.Literal(values['marker'])))
        # CREATE DATABASE is deliberately outside a transaction (PostgreSQL).
        # If interruption occurs before COMMENT, the database can only be
        # adopted when its owner is the previously marked migration role.
        if not database:
            db.execute(sql.SQL('CREATE DATABASE {} OWNER {} TEMPLATE template0').format(sql.Identifier(values['database']), sql.Identifier(values['migrator'])))
        db.execute(sql.SQL('COMMENT ON DATABASE {} IS {}').format(sql.Identifier(values['database']), sql.Literal(values['marker'])))
        db.execute(sql.SQL('REVOKE ALL ON DATABASE {} FROM PUBLIC').format(sql.Identifier(values['database'])))
        db.execute(sql.SQL('GRANT CONNECT ON DATABASE {} TO {}, {}').format(sql.Identifier(values['database']), sql.Identifier(values['migrator']), sql.Identifier(values['runtime'])))
