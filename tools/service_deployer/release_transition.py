"""Atomic compatible-release transitions on the original owned PG session.

Admission/signature and physical Django lineage validation are the caller's
responsibility. The public compatible apply path never runs migrations. Its
private fenced transactional core is also used by the fixed Django migration
adapter; neither path starts applications, changes channel switches or restores
data. An original receipt cannot reclaim a head that has since moved on.
"""
from dataclasses import fields
import hashlib
import re

import psycopg

from .installation_fence import PostgresInstallFence
from .upgrade_contract import ReleaseTransition
from .transition_state import parse_transition_state


SCHEMA_MARKER = 'siteos.conversations.release_transition.v1'
_NAMES = tuple(field.name for field in fields(ReleaseTransition))
_SELECT = ','.join(_NAMES) + ',fingerprint,initialization_fingerprint'
_COLUMNS = [
    ('request_id', 'uuid', True), ('installation_id', 'uuid', True),
    ('instance_id', 'text', True), ('from_release', 'text', True),
    ('to_release', 'text', True), ('from_epoch', 'bigint', True),
    ('to_epoch', 'bigint', True), ('schema_hash', 'text', True),
    ('contract_hash', 'text', True), ('mode', 'text', True),
    ('reverts', 'uuid', False), ('fingerprint', 'text', True),
    ('initialization_fingerprint', 'text', True),
]


class PostgresReleaseTransition:
    def __init__(self, connection, transition):
        if (not isinstance(connection, psycopg.Connection) or connection.closed
                or connection.autocommit is not True
                or not isinstance(transition, ReleaseTransition)):
            raise ValueError('版本切换需要独立PG会话和封闭的已验证合同。')
        self.connection = connection
        self.transition = transition
        self.fence = self._fence(transition.from_release)

    def _fence(self, digest):
        return PostgresInstallFence(self.connection,
            operation_id=self.transition.installation_id,
            instance_id=self.transition.instance_id, release_digest=digest)

    def _public_identity(self, release):
        rows = self.connection.execute('''SELECT id,operation_id::text,instance_id,
            release_digest,fingerprint,workspace_id
            FROM public.identity_serviceinstallation''').fetchall()
        if (len(rows) != 1 or rows[0][:4] != (1, self.transition.installation_id,
                self.transition.instance_id, release)
                or not re.fullmatch('[a-f0-9]{64}', rows[0][4])):
            raise ValueError('原业务身份或当前发行物与切换合同不匹配。')
        if self.connection.execute('SELECT enabled FROM public.identity_workspace WHERE id=%s',
                (rows[0][5],)).fetchone() != (True,):
            raise ValueError('原工作区不存在或已停用。')
        return rows[0][4]

    def _quiescent(self):
        if self.connection.execute('''SELECT EXISTS(SELECT 1 FROM pg_stat_activity
                WHERE datname=current_database() AND pid<>pg_backend_pid()
                AND (backend_type='client backend' OR backend_type IS NULL))''').fetchone()[0]:
            raise ValueError('原数据库仍有其他客户端会话；未终止或接管。')
        # Stop/disable admission is coordinated by the fixed deployment worker.
        # Table locks also serialize any already-arriving business statements.
        self.connection.execute('''LOCK TABLE public.identity_serviceinstallation,
            public.identity_workspace,public.conversation_account,
            public.conversation_delivery_attempt,public.identity_mediaupload,
            public.identity_mediavolume IN ACCESS EXCLUSIVE MODE NOWAIT''')
        busy = self.connection.execute('''SELECT
            EXISTS(SELECT 1 FROM public.conversation_account
                WHERE send_enabled IS DISTINCT FROM false OR receive_enabled IS DISTINCT FROM false)
            OR EXISTS(SELECT 1 FROM public.conversation_delivery_attempt WHERE status='claimed')
            OR EXISTS(SELECT 1 FROM public.identity_mediaupload WHERE state='writing')
            OR EXISTS(SELECT 1 FROM public.identity_mediavolume WHERE maintenance_id IS NOT NULL)''').fetchone()[0]
        if busy:
            raise ValueError('渠道未暂停、任务仍在执行或媒体维护未结束。')

    def _journal(self, *, create):
        metadata = self.connection.execute('''SELECT pg_get_userbyid(nspowner)=current_user,
            obj_description(oid,'pg_namespace') FROM pg_namespace
            WHERE nspname='siteos_release_control' ''').fetchone()
        if metadata is None and create:
            self.connection.execute('CREATE SCHEMA siteos_release_control AUTHORIZATION CURRENT_USER')
            self.connection.execute('REVOKE ALL ON SCHEMA siteos_release_control FROM PUBLIC')
            self.connection.execute("COMMENT ON SCHEMA siteos_release_control IS 'siteos.conversations.release_transition.v1'")
            self.connection.execute('''CREATE TABLE siteos_release_control.release_transition (
                request_id uuid PRIMARY KEY,installation_id uuid NOT NULL,
                instance_id text NOT NULL,from_release text NOT NULL,to_release text NOT NULL,
                from_epoch bigint NOT NULL,to_epoch bigint NOT NULL UNIQUE,
                schema_hash text NOT NULL,contract_hash text NOT NULL,mode text NOT NULL,
                reverts uuid,fingerprint text NOT NULL,initialization_fingerprint text NOT NULL)''')
            self.connection.execute('REVOKE ALL ON TABLE siteos_release_control.release_transition FROM PUBLIC')
            metadata = (True, SCHEMA_MARKER)
        if metadata != (True, SCHEMA_MARKER):
            raise ValueError('版本回执命名空间缺失或不属于原执行器。')
        objects = self.connection.execute('''SELECT c.relname,c.relkind,
            pg_get_userbyid(c.relowner)=current_user,c.relpersistence,c.relrowsecurity,c.relforcerowsecurity
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='siteos_release_control' ORDER BY c.relname''').fetchall()
        if objects != [('release_transition','r',True,'p',False,False),
                ('release_transition_pkey','i',True,'p',False,False),
                ('release_transition_to_epoch_key','i',True,'p',False,False)]:
            raise ValueError('版本回执含未知对象或归属变化。')
        columns = self.connection.execute('''SELECT attname,format_type(atttypid,atttypmod),attnotnull
            FROM pg_attribute WHERE attrelid='siteos_release_control.release_transition'::regclass
            AND attnum>0 AND NOT attisdropped ORDER BY attnum''').fetchall()
        if columns != _COLUMNS:
            raise ValueError('版本回执字段合同已经变化。')
        unsafe = self.connection.execute('''SELECT
            EXISTS(SELECT 1 FROM pg_attribute
                WHERE attrelid='siteos_release_control.release_transition'::regclass AND attnum>0
                AND (attisdropped OR atthasdef OR attidentity<>'' OR attgenerated<>'' OR attacl IS NOT NULL))
            OR EXISTS(SELECT 1 FROM pg_trigger
                WHERE tgrelid='siteos_release_control.release_transition'::regclass AND NOT tgisinternal)
            OR EXISTS(SELECT 1 FROM pg_rewrite
                WHERE ev_class='siteos_release_control.release_transition'::regclass)
            OR EXISTS(SELECT 1 FROM pg_policy
                WHERE polrelid='siteos_release_control.release_transition'::regclass)
            OR EXISTS(SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                WHERE n.nspname='siteos_release_control')
            OR EXISTS(SELECT 1 FROM pg_namespace n,
                LATERAL aclexplode(coalesce(n.nspacl,acldefault('n',n.nspowner))) a
                WHERE n.nspname='siteos_release_control' AND a.grantee<>n.nspowner)
            OR EXISTS(SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace,
                LATERAL aclexplode(coalesce(c.relacl,acldefault('r',c.relowner))) a
                WHERE n.nspname='siteos_release_control' AND c.relkind='r' AND a.grantee<>c.relowner)
            OR EXISTS(SELECT 1 FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace
                WHERE n.nspname='siteos_release_control'
                AND t.oid NOT IN ('siteos_release_control.release_transition'::regtype,
                    (SELECT typarray FROM pg_type WHERE oid='siteos_release_control.release_transition'::regtype)))
            ''').fetchone()[0]
        if unsafe:
            raise ValueError('版本回执权限或执行对象超出已批准合同。')
        constraints = self.connection.execute('''SELECT conname,contype,conkey,
            condeferrable,condeferred,convalidated,confrelid
            FROM pg_constraint WHERE conrelid='siteos_release_control.release_transition'::regclass
            AND contype<>'n'
            ORDER BY conname''').fetchall()
        if constraints != [('release_transition_pkey','p',[1],False,False,True,0),
                ('release_transition_to_epoch_key','u',[7],False,False,True,0)]:
            raise ValueError('版本回执约束发生变化。')
        # PostgreSQL 18 represents NOT NULL as pg_constraint rows; earlier
        # supported servers expose the same invariant only as attnotnull.
        not_null = self.connection.execute('''SELECT conkey,convalidated,condeferrable,condeferred
            FROM pg_constraint WHERE conrelid='siteos_release_control.release_transition'::regclass
            AND contype='n' ORDER BY conkey''').fetchall()
        required = [([i],True,False,False) for i,column in enumerate(_COLUMNS,1) if column[2]]
        version = int(self.connection.execute("SELECT current_setting('server_version_num')").fetchone()[0])
        if not_null != (required if version>=180000 else []):
            raise ValueError('版本回执非空约束发生变化。')
        indexes = self.connection.execute('''SELECT i.indisvalid,i.indisready,i.indislive,
            i.indisunique,i.indexprs IS NULL,i.indpred IS NULL,am.amname
            FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid JOIN pg_am am ON am.oid=c.relam
            WHERE i.indrelid='siteos_release_control.release_transition'::regclass''').fetchall()
        if len(indexes)!=2 or any(row!=(True,True,True,True,True,True,'btree') for row in indexes):
            raise ValueError('版本回执索引无效。')

    def _receipts(self):
        rows = self.connection.execute('SELECT '+_SELECT+
            ' FROM siteos_release_control.release_transition ORDER BY to_epoch').fetchall()
        result = {}
        previous = None
        for row in rows:
            values = list(row[:len(_NAMES)])
            for position in (0,1,10):
                if values[position] is not None: values[position] = str(values[position])
            transition = ReleaseTransition(**dict(zip(_NAMES,values)))
            fingerprint, initialization = row[-2:]
            if (fingerprint != hashlib.sha256(transition.document()).hexdigest()
                    or not re.fullmatch('[a-f0-9]{64}', initialization)
                    or transition.installation_id != self.transition.installation_id
                    or transition.instance_id != self.transition.instance_id):
                raise ValueError('原版本回执内容已经变化。')
            if previous is not None:
                old, old_initialization = previous
                if ((transition.from_release,transition.from_epoch,initialization)
                        !=(old.to_release,old.to_epoch,old_initialization)):
                    raise ValueError('原版本回执链不连续。')
            self._rollback_target(transition, result)
            result[transition.request_id] = (transition,initialization)
            previous = (transition,initialization)
        return result

    @staticmethod
    def _rollback_target(transition, receipts):
        if transition.mode != 'rollback':return
        original = receipts.get(transition.reverts)
        if original is None:
            raise ValueError('回退必须绑定已完成的原升级回执。')
        source = original[0]
        if (source.mode != 'upgrade' or transition.schema_hash != source.schema_hash
                or (transition.from_release,transition.to_release,transition.from_epoch)
                   !=(source.to_release,source.from_release,source.to_epoch)):
            raise ValueError('回退与原升级或当前代次不匹配。')

    def _validate(self, callback):
        if not callable(callback):
            raise ValueError('缺少实际业务schema核对器。')
        self.fence._active_pid = self.connection.info.backend_pid
        try:
            if callback(self.connection) != self.transition.schema_hash:
                raise ValueError('实际业务schema与兼容合同不匹配。')
        finally:
            self.fence._active_pid = None

    def _replay(self, receipts, validate_schema):
        stored = receipts.get(self.transition.request_id)
        if stored is None:
            raise ValueError('不存在本次原请求的已提交回执。')
        if stored[0] != self.transition:
            raise ValueError('同一请求不能复用另一切换合同。')
        if self._fence(self.transition.to_release)._record() != self.transition.to_epoch:
            raise ValueError('当前版本已由后续请求推进；历史请求不可接管。')
        if stored[1] != self._public_identity(self.transition.to_release):
            raise ValueError('原初始化身份与回执不匹配。')
        self._validate(validate_schema)
        return self._result(True)

    def _result(self, replayed):
        return {'request_id':self.transition.request_id,'installation_id':self.transition.installation_id,
            'instance_id':self.transition.instance_id,'release_digest':self.transition.to_release,
            'epoch':self.transition.to_epoch,'fingerprint':hashlib.sha256(self.transition.document()).hexdigest(),
            'replayed':replayed}

    def inspect(self, *, validate_schema):
        try:
            with self.fence._locked(),self.connection.transaction():
                self.connection.execute('SET TRANSACTION READ ONLY')
                self._journal(create=False)
                return self._replay(self._receipts(),validate_schema)
        except psycopg.Error:
            raise ValueError('原版本回执无法可靠核对；未修改数据库。') from None

    def inspect_state(self, *, validate_schema):
        """Explicit before/after facts under the original native lock.

        This does not create a journal or authorize continuation. Absence is
        proved only in a readonly repeatable snapshot with the original head,
        identity, physical schema and any existing receipt chain intact.
        A later write must independently recheck under fresh authority.
        """
        t=self.transition
        try:
            with self.fence._locked(),self.connection.transaction():
                self.connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                namespace=self.connection.execute("SELECT oid FROM pg_namespace WHERE nspname='siteos_release_control'").fetchone()
                receipts={}
                if namespace is not None:
                    self._journal(create=False)
                    receipts=self._receipts()
                if t.request_id in receipts:
                    receipt=self._replay(receipts,validate_schema)
                    initialization=receipts[t.request_id][1]
                    outcome,release,epoch='committed',t.to_release,t.to_epoch
                else:
                    if self.fence._record()!=t.from_epoch:
                        raise ValueError('原生指针不在转换前代次，未证明未提交。')
                    initialization=self._public_identity(t.from_release)
                    if receipts:
                        last,original_initialization=list(receipts.values())[-1]
                        if (last.to_release,last.to_epoch,original_initialization)!=(t.from_release,t.from_epoch,initialization):
                            raise ValueError('原生指针与已认证版本回执链不符。')
                    self._rollback_target(t,receipts)
                    self._validate(validate_schema)
                    outcome,release,epoch='not_committed',t.from_release,t.from_epoch
                    receipt=None
                return parse_transition_state(t,{'schema_version':1,'request_id':t.request_id,
                    'installation_id':t.installation_id,'instance_id':t.instance_id,
                    'fingerprint':hashlib.sha256(t.document()).hexdigest(),'schema_hash':t.schema_hash,
                    'initialization_fingerprint':initialization,'outcome':outcome,
                    'release_digest':release,'epoch':epoch,'transition':receipt})
        except psycopg.Error:
            raise ValueError('原生转换状态无法可靠核对；未修改数据库。') from None

    def apply(self, *, validate_schema):
        try:
            with self.fence._locked(),self.connection.transaction():
                return self._apply_locked(validate_schema=validate_schema)
        except psycopg.Error:
            raise ValueError('版本切换未完成；本次数据库事务已回滚。') from None

    def _apply_locked(self, *, validate_schema, prepare_schema=None):
        """Shared journal/CAS inside the caller's fenced database transaction.

        A uses the original raw PG transaction. The fixed Django migration
        adapter uses Django atomic on that SAME connection, so schema editors,
        recorder writes, the final receipt and epoch share one commit.
        Not a public authorization or arbitrary migration entry point.
        """
        if self.connection.info.transaction_status.name!='INTRANS':
            raise ValueError('版本切换必须位于原会话事务中。')
        if not self.connection.execute('''SELECT EXISTS(SELECT 1 FROM pg_locks
                WHERE locktype='advisory' AND pid=pg_backend_pid()
                AND classid=%s AND objid=%s AND objsubid=2)''',
                (1397314629,1229869908)).fetchone()[0]:
            raise ValueError('版本切换缺少原会话执行锁。')
        self.connection.execute("SET LOCAL lock_timeout='2s'")
        self._quiescent()
        self._journal(create=True)
        receipts = self._receipts()
        if self.transition.request_id in receipts:
            return self._replay(receipts,validate_schema)
        if self.fence._record() != self.transition.from_epoch:
            raise ValueError('原数据库代次已变化。')
        initialization = self._public_identity(self.transition.from_release)
        if receipts:
            last, original_initialization = list(receipts.values())[-1]
            if ((last.to_release,last.to_epoch,original_initialization)
                    !=(self.transition.from_release,self.transition.from_epoch,initialization)):
                raise ValueError('当前指针与原版本回执链不匹配。')
        self._rollback_target(self.transition,receipts)
        if prepare_schema is not None:
            prepare_schema(self.connection)
        self._validate(validate_schema)
        values = [getattr(self.transition,name) for name in _NAMES]
        values += [hashlib.sha256(self.transition.document()).hexdigest(),initialization]
        self.connection.execute('INSERT INTO siteos_release_control.release_transition ('+_SELECT+
            ') VALUES ('+','.join(['%s']*len(values))+')',values)
        updated = self.connection.execute('''UPDATE public.identity_serviceinstallation
            SET release_digest=%s WHERE id=1 AND operation_id=%s AND instance_id=%s
            AND release_digest=%s AND fingerprint=%s''',
            (self.transition.to_release,self.transition.installation_id,self.transition.instance_id,
                self.transition.from_release,initialization))
        advanced = self.connection.execute('''UPDATE siteos_deployment.install_fence
            SET release_digest=%s,epoch=%s WHERE id=1 AND operation_id=%s AND instance_id=%s
            AND release_digest=%s AND epoch=%s''',
            (self.transition.to_release,self.transition.to_epoch,self.transition.installation_id,
                self.transition.instance_id,self.transition.from_release,self.transition.from_epoch))
        if updated.rowcount!=1 or advanced.rowcount!=1:
            raise ValueError('版本指针未同时推进。')
        result = self._replay(self._receipts(),validate_schema)
        result['replayed'] = False
        return result
