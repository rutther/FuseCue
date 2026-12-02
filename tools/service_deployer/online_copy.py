"""Bounded compatible text copy on an original fenced PostgreSQL connection.

The signed-source adapter must supply the closed spec and prove compatible
writers/Root authority. This primitive does not authorize maintenance, advance
release epochs, apply Django migrations, switch readers, or run arbitrary SQL.
Runtime roles never receive access to the private checkpoint journal.
"""
import re

import psycopg
from psycopg import sql

from .installation_fence import PostgresInstallFence,StaleInstallEpoch
from .online_copy_contract import OnlineCopySpec
from .online_copy_protocol import checkpoint_digest

MARKER='siteos.conversations.online_copy.v1'
TABLE='siteos_online_copy.copy_step'
COLUMNS=[('operation_id','uuid',True),('step_id','text',True),('installation_id','uuid',True),
    ('source_epoch','bigint',True),('specification','text',True),('cursor','bigint',True),
    ('upper_bound','bigint',True),('rounds','integer',True),('copied_rows','bigint',True),('status','text',True)]




class PostgresOnlineCopy:
    def __init__(self,connection,spec):
        if (not isinstance(connection,psycopg.Connection) or connection.closed
                or connection.autocommit is not True or not isinstance(spec,OnlineCopySpec)):
            raise ValueError('在线复制需要原独立PG所有者会话和封闭合同。')
        self.connection,self.spec=connection,spec
        self.fence=PostgresInstallFence(connection,operation_id=spec.installation_id,
            instance_id=spec.instance_id,release_digest=spec.source_release)
        self.table=sql.Identifier('public',spec.table)
        self.pk,self.source,self.target=map(sql.Identifier,(spec.pk_column,spec.source_column,spec.target_column))

    def _lock_table(self,*,final=False):
        # Pin the named relation before reading its rewrite/shape metadata.
        # Ordinary concurrent writers also use ROW EXCLUSIVE and remain allowed.
        mode=sql.SQL('SHARE' if final else 'ROW EXCLUSIVE')
        self.connection.execute(sql.SQL('LOCK TABLE ONLY {} IN {} MODE NOWAIT').format(self.table,mode))

    def _table(self):
        c=self.connection;s=self.spec
        row=c.execute('''SELECT x.oid,x.relkind,pg_get_userbyid(x.relowner)=current_user,x.relpersistence,
            x.relrowsecurity,x.relforcerowsecurity FROM pg_class x JOIN pg_namespace n ON n.oid=x.relnamespace
            WHERE n.nspname='public' AND x.relname=%s''',[s.table]).fetchone()
        if row is None or row[1:]!=('r',True,'p',False,False):raise ValueError('复制表的归属或物理类型不匹配。')
        oid=row[0]
        fields={r[0]:r[1:] for r in c.execute('''SELECT attname,format_type(atttypid,atttypmod),attnotnull,attnum
            FROM pg_attribute WHERE attrelid=%s AND attnum>0 AND NOT attisdropped''',[oid])}
        pk,source,target=(fields.get(name) for name in (s.pk_column,s.source_column,s.target_column))
        def text_width(kind):
            if kind=='text':return float('inf')
            match=re.fullmatch(r'character varying\(([1-9][0-9]*)\)',kind)
            return int(match[1]) if match else None
        if (pk is None or pk[0] not in ('integer','bigint') or pk[1] is not True
                or source is None or target is None or source[1] is not True or target[1] is not False
                or text_width(source[0]) is None or text_width(target[0]) is None
                or text_width(target[0])<text_width(source[0])):raise ValueError('当前声明仅支持正整数主键及兼容可空文本目标。')
        keys=c.execute("SELECT conkey,condeferrable,convalidated FROM pg_constraint WHERE conrelid=%s AND contype='p'",[oid]).fetchall()
        if keys!=[([pk[2]],False,True)] or c.execute('''SELECT
            EXISTS(SELECT 1 FROM pg_trigger WHERE tgrelid=%s AND NOT tgisinternal)
            OR EXISTS(SELECT 1 FROM pg_rewrite WHERE ev_class=%s)
            OR EXISTS(SELECT 1 FROM pg_inherits WHERE inhrelid=%s OR inhparent=%s)''',[oid]*4).fetchone()[0]:
            raise ValueError('复制表的主键、继承或执行规则超出声明范围。')

    def _journal(self,*,create,write=False,final=False):
        c=self.connection
        meta=c.execute("SELECT pg_get_userbyid(nspowner)=current_user,obj_description(oid,'pg_namespace') FROM pg_namespace WHERE nspname='siteos_online_copy'").fetchone()
        if meta is None:
            if not create:return False
            c.execute('CREATE SCHEMA siteos_online_copy AUTHORIZATION CURRENT_USER')
            c.execute('REVOKE ALL ON SCHEMA siteos_online_copy FROM PUBLIC')
            c.execute("COMMENT ON SCHEMA siteos_online_copy IS 'siteos.conversations.online_copy.v1'")
            c.execute('''CREATE TABLE siteos_online_copy.copy_step(operation_id uuid NOT NULL,step_id text NOT NULL,
                installation_id uuid NOT NULL,source_epoch bigint NOT NULL,specification text NOT NULL,
                cursor bigint NOT NULL,upper_bound bigint NOT NULL,rounds integer NOT NULL,copied_rows bigint NOT NULL,
                status text NOT NULL,PRIMARY KEY(operation_id,step_id))''')
            c.execute('REVOKE ALL ON TABLE siteos_online_copy.copy_step FROM PUBLIC')
            meta=(True,MARKER)
        if meta!=(True,MARKER):raise ValueError('在线复制进度命名空间不属于原执行器。')
        if create or write:
            # FOR UPDATE alone only gives ROW SHARE on the relation. Pin it
            # before catalog checks so a concurrent CREATE TRIGGER cannot be
            # installed after validation and fire during the checkpoint UPDATE.
            c.execute('LOCK TABLE ONLY siteos_online_copy.copy_step IN ROW EXCLUSIVE MODE NOWAIT')
        elif final:
            c.execute('LOCK TABLE ONLY siteos_online_copy.copy_step IN SHARE MODE NOWAIT')
        objects=c.execute('''SELECT x.relname,x.relkind,pg_get_userbyid(x.relowner)=current_user,
            x.relpersistence,x.relrowsecurity,x.relforcerowsecurity FROM pg_class x JOIN pg_namespace n ON n.oid=x.relnamespace
            WHERE n.nspname='siteos_online_copy' ORDER BY x.relname''').fetchall()
        if objects!=[('copy_step','r',True,'p',False,False),('copy_step_pkey','i',True,'p',False,False)]:raise ValueError('进度表含未知对象或归属变化。')
        columns=c.execute("SELECT attname,format_type(atttypid,atttypmod),attnotnull FROM pg_attribute WHERE attrelid='siteos_online_copy.copy_step'::regclass AND attnum>0 AND NOT attisdropped ORDER BY attnum").fetchall()
        constraints=c.execute("SELECT conname,contype,conkey,condeferrable,convalidated FROM pg_constraint WHERE conrelid='siteos_online_copy.copy_step'::regclass AND contype<>'n' ORDER BY conname").fetchall()
        if columns!=COLUMNS or constraints!=[('copy_step_pkey','p',[1,2],False,True)]:raise ValueError('进度表字段或约束已变化。')
        unsafe=c.execute('''SELECT
            EXISTS(SELECT 1 FROM pg_namespace n,LATERAL aclexplode(coalesce(n.nspacl,acldefault('n',n.nspowner))) a WHERE n.nspname='siteos_online_copy' AND a.grantee<>n.nspowner)
            OR EXISTS(SELECT 1 FROM pg_class x JOIN pg_namespace n ON n.oid=x.relnamespace,LATERAL aclexplode(coalesce(x.relacl,acldefault('r',x.relowner))) a WHERE n.nspname='siteos_online_copy' AND a.grantee<>x.relowner)
            OR EXISTS(SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='siteos_online_copy')
            OR EXISTS(SELECT 1 FROM pg_trigger WHERE tgrelid='siteos_online_copy.copy_step'::regclass AND NOT tgisinternal)
            OR EXISTS(SELECT 1 FROM pg_rewrite WHERE ev_class='siteos_online_copy.copy_step'::regclass)
            OR EXISTS(SELECT 1 FROM pg_inherits WHERE inhrelid='siteos_online_copy.copy_step'::regclass OR inhparent='siteos_online_copy.copy_step'::regclass)
            OR EXISTS(SELECT 1 FROM pg_policy WHERE polrelid='siteos_online_copy.copy_step'::regclass)
            OR EXISTS(SELECT 1 FROM pg_attribute WHERE attrelid='siteos_online_copy.copy_step'::regclass AND attnum>0 AND (attisdropped OR atthasdef OR attidentity<>'' OR attgenerated<>'' OR attacl IS NOT NULL))''').fetchone()[0]
        if unsafe:raise ValueError('进度表权限或执行对象不匹配。')
        return True

    def _row(self,*,lock=False):
        s=self.spec
        owners=self.connection.execute('SELECT DISTINCT operation_id::text FROM ONLY siteos_online_copy.copy_step WHERE installation_id=%s AND source_epoch=%s',[s.installation_id,s.source_epoch]).fetchall()
        if any(row[0]!=s.operation_id for row in owners):raise ValueError('原代次存在其他逻辑操作，不能收编或绕过进度。')
        row=self.connection.execute('SELECT specification,installation_id::text,source_epoch,cursor,upper_bound,rounds,copied_rows,status FROM ONLY siteos_online_copy.copy_step WHERE operation_id=%s AND step_id=%s'+(' FOR UPDATE' if lock else ''),[s.operation_id,s.step_id]).fetchone()
        if row is None:return None
        if (row[:3]!=(s.document().decode(),s.installation_id,s.source_epoch)
                or any(type(v) is not int or not 0<=v<2**63 for v in row[3:7])
                or row[3]>row[4] or row[5]>s.max_rounds or row[7] not in ('copying','complete')
                or row[7]=='complete' and row[3]!=row[4]):
            raise ValueError('原进度与固定合同或有界检查点不匹配。')
        return dict(zip(('cursor','upper_bound','rounds','copied_rows','status'),row[3:]))

    def _summary(self):
        row=self.connection.execute(sql.SQL('SELECT min({pk}),max({pk}),count(*) FILTER (WHERE {target} IS NULL),count(*) FILTER (WHERE {target} IS NOT NULL AND {target} IS DISTINCT FROM {source}) FROM ONLY {table}').format(pk=self.pk,target=self.target,source=self.source,table=self.table)).fetchone()
        if row[0] is not None and row[0]<1:raise ValueError('复制范围包含声明外的非正主键。')
        return row[1] or 0,row[2],row[3]

    def _public(self,state,updated=0):
        return {'operation_id':self.spec.operation_id,'step_id':self.spec.step_id,'source_epoch':self.spec.source_epoch,
            **state,'updated_rows':updated}

    def _save(self,state):
        s=self.spec
        changed=self.connection.execute('''UPDATE ONLY siteos_online_copy.copy_step SET cursor=%s,upper_bound=%s,
            rounds=%s,copied_rows=%s,status=%s WHERE operation_id=%s AND step_id=%s AND specification=%s''',
            [state[k] for k in ('cursor','upper_bound','rounds','copied_rows','status')]+[s.operation_id,s.step_id,s.document().decode()])
        if changed.rowcount!=1:raise ValueError('原进度在本批次提交前已变化。')

    def _expected(self,state,expected_checkpoint):
        if expected_checkpoint is None:return
        if (not isinstance(expected_checkpoint,str) or not re.fullmatch('[a-f0-9]{64}',expected_checkpoint)
                or checkpoint_digest(self.spec,self._public(state) if state is not None else None)!=expected_checkpoint):
            raise ValueError('原复制检查点已变化，未将旧子任务重放为下一批。')

    def begin(self,*,expected_checkpoint=None):
        s=self.spec
        with self.fence.step(s.source_epoch),self.connection.transaction():
            self._lock_table();self._table();upper,_,_=self._summary();self._journal(create=True)
            state=self._row(lock=True)
            self._expected(state,expected_checkpoint)
            self._journal(create=False,write=True)
            if state is None:
                self.connection.execute('INSERT INTO siteos_online_copy.copy_step VALUES(%s,%s,%s,%s,%s,0,%s,0,0,\'copying\')',
                    [s.operation_id,s.step_id,s.installation_id,s.source_epoch,s.document().decode(),upper])
                state=self._row(lock=True)
            self._table()
        return self._public(state)

    def inspect(self):
        with self.fence.step(self.spec.source_epoch),self.connection.transaction():
            self.connection.execute('SET TRANSACTION READ ONLY');self._table()
            state=self._row() if self._journal(create=False) else None
        return self._public(state) if state is not None else None

    def _copy_row(self,identity,source):
        return self.connection.execute(sql.SQL('UPDATE ONLY {table} SET {target}={source} WHERE {pk}=%s AND {target} IS NULL AND {source} IS NOT DISTINCT FROM %s').format(table=self.table,target=self.target,source=self.source,pk=self.pk),[identity,source]).rowcount

    def batch(self,*,expected_checkpoint=None):
        s=self.spec;updated=0
        with self.fence.step(s.source_epoch),self.connection.transaction():
            self.connection.execute("SET LOCAL lock_timeout='2s'");self._lock_table();self._table()
            if not self._journal(create=False,write=True):raise ValueError('原在线复制尚未登记。')
            state=self._row(lock=True)
            if state is None:raise ValueError('原在线复制步骤缺失。')
            self._expected(state,expected_checkpoint)
            if state['status']!='complete':
                rows=self.connection.execute(sql.SQL('SELECT {pk},{source} FROM ONLY {table} WHERE {pk}>%s AND {pk}<=%s ORDER BY {pk} LIMIT %s').format(pk=self.pk,source=self.source,table=self.table),[state['cursor'],state['upper_bound'],s.batch_size]).fetchall()
                for identity,source in rows:updated+=self._copy_row(identity,source)
                state['copied_rows']+=updated
                if rows:state['cursor']=rows[-1][0]
                else:
                    upper,missing,conflicts=self._summary()
                    if conflicts:raise ValueError('目标已有冲突的新值；未覆盖或认证完成。')
                    if missing:
                        if state['rounds']>=s.max_rounds:raise ValueError('尾部核对仍有未复制行，需要检查兼容写入者。')
                        state.update(cursor=0,upper_bound=upper,rounds=state['rounds']+1)
                    else:state.update(cursor=state['upper_bound'],status='complete')
                self._table();self._journal(create=False,write=True);self._save(state)
        # A reply lost here must leave committed data AND checkpoint visible.
        return self._public(state,updated)

    def verify_complete(self):
        with self.fence.step(self.spec.source_epoch),self.connection.transaction():
            self.connection.execute('SET TRANSACTION READ ONLY');self._table()
            if not self._journal(create=False):raise ValueError('缺少原复制证明。')
            state=self._row();_,missing,conflicts=self._summary()
            if state is None or state['status']!='complete' or missing or conflicts:
                raise ValueError('复制尚未通过当前全量后置核验。')
        return self._public(state)

    def verify_complete_locked(self):
        """Join the final release transaction; never copy, commit or relock.

        The trusted caller must quiesce writers and compose this check with its
        version receipt. SHARE locks retain the checked rows/checkpoint against
        new writers and execution DDL until that SAME transaction ends. This
        proves copy data only, not Root authority or the whole schema graph.
        """
        c=self.connection
        if c.closed or c.info.transaction_status.name!='INTRANS':
            raise ValueError('最终复制核验必须加入原数据库事务。')
        if not c.execute('''SELECT EXISTS(SELECT 1 FROM pg_locks WHERE locktype='advisory'
                AND pid=pg_backend_pid() AND classid=%s AND objid=%s AND objsubid=2)''',
                (1397314629,1229869908)).fetchone()[0]:
            raise ValueError('最终复制核验缺少原会话执行锁。')
        if self.fence._record()!=self.spec.source_epoch:
            raise ValueError('最终复制核验的原代次已变化。')
        c.execute("SET LOCAL lock_timeout='2s'")
        self._lock_table(final=True);self._table()
        if not self._journal(create=False,final=True):raise ValueError('缺少原复制证明。')
        state=self._row();_,missing,conflicts=self._summary()
        if state is None or state['status']!='complete' or missing or conflicts:
            raise ValueError('最终事务中的复制数据尚未完整一致。')
        return self._public(state)

    def inspect_retained(self,current_fence,epoch):
        """Original checkpoint history under a currently admitted deployment.

        Does not access old source tables/columns or certify their current data.
        The caller supplies its existing fixed current fence, not a Web-selected
        release. Original specification matching remains mandatory after epoch
        advancement or later schema contraction.
        """
        s=self.spec
        if (not isinstance(current_fence,PostgresInstallFence) or current_fence.connection is not self.connection
                or current_fence.identity[:2]!=(s.installation_id,s.instance_id)
                or type(epoch) is not int or epoch<s.source_epoch
                or epoch==s.source_epoch and current_fence.identity[2]!=s.source_release):
            raise ValueError('历史复制读取需要同一部署的当前执行合同。')
        with current_fence.step(epoch),self.connection.transaction():
            self.connection.execute('SET TRANSACTION READ ONLY')
            state=self._row() if self._journal(create=False) else None
        return self._public(state) if state is not None else None
