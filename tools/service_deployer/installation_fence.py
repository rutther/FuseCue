"""PG-session installation serialization and durable operation epochs.

This is a privileged management primitive, not recovery authorization. A
coordinator must validate resources/DB ownership and authorize an epoch change.
Use the SAME raw PG session for the guarded Django queries. A replacement
connection must fail, never silently continue without the advisory lock.
"""
from contextlib import contextmanager
import re
import uuid
import psycopg


class InstallFenceError(ValueError):pass
class InstallFenceBusy(InstallFenceError):pass
class StaleInstallEpoch(InstallFenceError):pass


LOCK=(1397314629,1229869908)
SCHEMA_MARKER='siteos.conversations.install_fence.v1'


class PostgresInstallFence:
    def __init__(self,connection,*,operation_id,instance_id,release_digest):
        try:
            operation=str(uuid.UUID(str(operation_id)))
            if (operation!=operation_id or not isinstance(instance_id,str)
                    or not re.fullmatch('[A-Za-z0-9._-]{1,100}',instance_id)
                    or not isinstance(release_digest,str) or not re.fullmatch('[a-f0-9]{64}',release_digest)):
                raise ValueError('Invalid installation identity')
        except (ValueError,TypeError):raise InstallFenceError('安装数据库身份无效。') from None
        self.connection=connection
        self.identity=(operation,instance_id,release_digest)
        self._active_pid=None

    def _session(self):
        if (not isinstance(self.connection,psycopg.Connection) or self.connection.closed
                or self.connection.autocommit is not True):
            raise InstallFenceError('安装管理要求明确的自动提交PG会话，不能借用运行事务。')
        row=self.connection.execute("""SELECT pg_get_userbyid(d.datdba)=current_user,
            r.rolsuper,r.rolcreatedb,r.rolcreaterole,r.rolreplication,r.rolbypassrls
            FROM pg_database d JOIN pg_roles r ON r.rolname=current_user
            WHERE d.datname=current_database()""").fetchone()
        if row!=(True,False,False,False,False,False):
            raise InstallFenceError('安装管理会话必须是独立数据库的最小权限所有者。')

    @staticmethod
    def _epoch(epoch):
        if type(epoch) is not int or not 1<=epoch<2**63:
            raise InstallFenceError('安装数据库代次无效。')
        return epoch

    @contextmanager
    def _locked(self):
        locked=False
        try:
            self._session()
            already=self.connection.execute("""SELECT EXISTS(SELECT 1 FROM pg_locks WHERE locktype='advisory'
                AND pid=pg_backend_pid() AND classid=%s AND objid=%s AND objsubid=2)""",LOCK).fetchone()[0]
            if already:raise InstallFenceBusy('此PG会话已有安装管理步骤，不能重入。')
            locked=self.connection.execute('SELECT pg_try_advisory_lock(%s,%s)',LOCK).fetchone()[0]
            if not locked:raise InstallFenceBusy('原安装SQL仍持有执行锁；未启动另一管理步骤。')
            yield
        except psycopg.Error:
            raise InstallFenceError('安装数据库执行保护无法核对，未降级继续。') from None
        finally:
            if locked and not self.connection.closed:
                try:self.connection.execute('SELECT pg_advisory_unlock(%s,%s)',LOCK)
                except psycopg.Error:
                    # Broken connections are never reused/reconnected by this
                    # primitive; server session end releases its own lock.
                    self.connection.close()

    def _record(self):
        metadata=self.connection.execute("""SELECT pg_get_userbyid(n.nspowner)=current_user,
            obj_description(n.oid,'pg_namespace') FROM pg_namespace n WHERE n.nspname='siteos_deployment'""").fetchone()
        if metadata!=(True,SCHEMA_MARKER):raise InstallFenceError('缺少原安装数据库执行记录，不能接管已有内容。')
        objects=self.connection.execute("""SELECT c.relname,c.relkind,pg_get_userbyid(c.relowner)=current_user,
            c.relpersistence,c.relrowsecurity FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='siteos_deployment' ORDER BY c.relname""").fetchall()
        if objects!=[('install_fence','r',True,'p',False),('install_fence_pkey','i',True,'p',False)]:
            raise InstallFenceError('安装数据库执行记录的结构或归属已经变化。')
        columns=self.connection.execute("""SELECT a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull
            FROM pg_attribute a WHERE a.attrelid='siteos_deployment.install_fence'::regclass
            AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum""").fetchall()
        expected=[('id','smallint',True),('operation_id','uuid',True),('instance_id','text',True),
                  ('release_digest','text',True),('epoch','bigint',True)]
        extended=expected+[('recovery_receipt','uuid',False),('recovery_from_epoch','bigint',False),('recovery_to_epoch','bigint',False)]
        if columns not in (expected,extended):raise InstallFenceError('安装数据库代次字段不匹配。')
        triggers=self.connection.execute("SELECT EXISTS(SELECT 1 FROM pg_trigger WHERE tgrelid='siteos_deployment.install_fence'::regclass AND NOT tgisinternal)").fetchone()[0]
        if triggers:raise InstallFenceError('安装数据库记录包含未批准的触发器。')
        rows=self.connection.execute('SELECT id,operation_id,instance_id,release_digest,epoch FROM siteos_deployment.install_fence').fetchall()
        if (len(rows)!=1 or rows[0][0]!=1 or tuple(map(str,rows[0][1:4]))!=self.identity):
            raise InstallFenceError('安装数据库记录不属于原任务或原发行物。')
        epoch=self._epoch(rows[0][4])
        if columns==extended:
            receipt,previous,target=self.connection.execute('SELECT recovery_receipt,recovery_from_epoch,recovery_to_epoch FROM siteos_deployment.install_fence').fetchone()
            if not (receipt is None and previous is None and target is None):
                if (receipt is None or previous is None or target is None
                        or not 1<=self._epoch(previous)<self._epoch(target)<=epoch):
                    raise InstallFenceError('原数据库恢复回执与代次不一致。')
        return epoch

    def bootstrap(self,epoch):
        """Fresh-only: all user tables and any pre-existing fence schema refuse."""
        self._epoch(epoch)
        with self._locked():
            occupied=self.connection.execute("""SELECT EXISTS(SELECT 1 FROM pg_tables
                WHERE schemaname<>'information_schema' AND schemaname NOT LIKE 'pg_%')
                OR EXISTS(SELECT 1 FROM pg_namespace WHERE nspname='siteos_deployment')""").fetchone()[0]
            if occupied:raise InstallFenceError('全新安装目标已有内容，不能重复初始化数据库执行记录。')
            with self.connection.transaction():
                self.connection.execute('CREATE SCHEMA siteos_deployment AUTHORIZATION CURRENT_USER')
                self.connection.execute('REVOKE ALL ON SCHEMA siteos_deployment FROM PUBLIC')
                self.connection.execute("COMMENT ON SCHEMA siteos_deployment IS 'siteos.conversations.install_fence.v1'")
                self.connection.execute('''CREATE TABLE siteos_deployment.install_fence (
                    id smallint PRIMARY KEY CHECK(id=1),operation_id uuid NOT NULL,instance_id text NOT NULL,
                    release_digest text NOT NULL,epoch bigint NOT NULL CHECK(epoch>0))''')
                self.connection.execute('INSERT INTO siteos_deployment.install_fence VALUES(1,%s,%s,%s,%s)',(*self.identity,epoch))
            self._record()

    def inspect(self):
        with self._locked():return {'operation_id':self.identity[0],'instance_id':self.identity[1],
                                   'release_digest':self.identity[2],'epoch':self._record()}

    def advance(self,previous_epoch,new_epoch):
        self._epoch(previous_epoch);self._epoch(new_epoch)
        if new_epoch<=previous_epoch:raise InstallFenceError('恢复代次必须向前推进。')
        with self._locked():
            with self.connection.transaction():
                if self._record()!=previous_epoch:raise StaleInstallEpoch('数据库代次已变化，旧恢复确认失效。')
                self.connection.execute('UPDATE siteos_deployment.install_fence SET epoch=%s WHERE id=1',(new_epoch,))

    def recover(self,previous_epoch,new_epoch,receipt):
        """CAS and last-transition receipt in the SAME SQL transaction.

        A missing reply can be reconciled only by the identical receipt/from/to;
        merely observing the desired epoch is not evidence of this transition.
        The root journal prevents another transition while one is unresolved.
        This private primitive is not Web/recovery authorization.
        """
        self._epoch(previous_epoch);self._epoch(new_epoch)
        try:
            if new_epoch<=previous_epoch or not isinstance(receipt,str) or str(uuid.UUID(receipt))!=receipt:
                raise ValueError('Invalid recovery receipt')
        except (ValueError,TypeError):raise InstallFenceError('恢复数据库代次或回执无效。') from None
        with self._locked():
            with self.connection.transaction():
                current=self._record()
                extended=self.connection.execute("SELECT EXISTS(SELECT 1 FROM pg_attribute WHERE attrelid='siteos_deployment.install_fence'::regclass AND attname='recovery_receipt' AND NOT attisdropped)").fetchone()[0]
                stored=self.connection.execute('SELECT recovery_receipt,recovery_from_epoch,recovery_to_epoch FROM siteos_deployment.install_fence').fetchone() if extended else (None,None,None)
                if current==new_epoch:
                    if (str(stored[0]),stored[1],stored[2])!=(receipt,previous_epoch,new_epoch):
                        raise StaleInstallEpoch('目标代次并非本次恢复回执的结果，未收编。')
                    return {'epoch':current,'receipt':receipt,'replayed':True}
                if current!=previous_epoch or (stored[0] is not None and str(stored[0])==receipt):
                    raise StaleInstallEpoch('原数据库代次或恢复回执已用于另一推进。')
                if not extended:
                    self.connection.execute('''ALTER TABLE siteos_deployment.install_fence
                        ADD COLUMN recovery_receipt uuid, ADD COLUMN recovery_from_epoch bigint,
                        ADD COLUMN recovery_to_epoch bigint''')
                self.connection.execute('''UPDATE siteos_deployment.install_fence SET epoch=%s,recovery_receipt=%s,
                    recovery_from_epoch=%s,recovery_to_epoch=%s WHERE id=1''',(new_epoch,receipt,previous_epoch,new_epoch))
                if self._record()!=new_epoch:raise InstallFenceError('数据库恢复结果未持久匹配。')
                return {'epoch':new_epoch,'receipt':receipt,'replayed':False}

    @contextmanager
    def step(self,epoch):
        self._epoch(epoch)
        with self._locked():
            if self._record()!=epoch:raise StaleInstallEpoch('旧安装任务的数据库执行身份已失效。')
            self._active_pid=self.connection.info.backend_pid
            try:yield self
            finally:self._active_pid=None

    def guard(self,execute,query,params,many,context):
        """Django execute_wrapper: never let reconnection lose the session lock."""
        wrapper=context.get('connection')
        if (self._active_pid is None or self.connection.closed
                or getattr(wrapper,'connection',None) is not self.connection
                or self.connection.info.backend_pid!=self._active_pid):
            raise InstallFenceError('管理SQL会话已变化或执行锁不在当前连接；拒绝继续。')
        return execute(query,params,many,context)
