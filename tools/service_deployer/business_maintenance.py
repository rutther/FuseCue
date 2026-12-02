"""Private PG channel-switch preservation for a single original upgrade.

Close captures the original switches before drain; it never cancels old work.
Pause/restore require the caller to stop/fence the exact application/workers,
and additionally refuse other database clients and claimed sends;
lease expiry is never proof that a sender died. Unknown sends remain unknown.
It does not open an HTTP route, stop a process, authorize maintenance, restore
data, or advertise the still-incomplete normal upgrade path.
"""
import hashlib
import json
import re

import psycopg
from psycopg.types.json import Jsonb,JsonbLoader

from .installation_fence import PostgresInstallFence
from .release_transition import PostgresReleaseTransition
from .upgrade_contract import ReleaseTransition,parse_transition


MARKER='siteos.conversations.business_maintenance.v1'
_COLUMNS=[('request_id','uuid',True),('contract','jsonb',True),
    ('contract_hash','text',True),('initialization','text',True),
    ('snapshot','jsonb',True),('snapshot_hash','text',True),
    ('restored_release','text',False),('restored_epoch','bigint',False)]


def _hash(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),
        allow_nan=False).encode()).hexdigest()


def compensation_transition(original,compensation):
    """Only the exact compatible reverse immediately after the original head."""
    if not isinstance(original,ReleaseTransition):raise ValueError('缺少原业务维护转换。')
    if compensation is None:return None
    expected_mode='rollback' if original.mode=='upgrade' else 'upgrade'
    expected_reverts=original.request_id if expected_mode=='rollback' else None
    if (not isinstance(compensation,ReleaseTransition)
            or compensation.mode!=expected_mode or compensation.reverts!=expected_reverts
            or compensation.installation_id!=original.installation_id
            or compensation.instance_id!=original.instance_id
            or compensation.schema_hash!=original.schema_hash
            or (compensation.from_release,compensation.to_release,compensation.from_epoch,compensation.to_epoch)
                !=(original.to_release,original.from_release,original.to_epoch,original.to_epoch+1)):
        raise ValueError('原开关恢复只能绑定同一升级的明确反向转换。')
    return compensation


def business_input(original,compensation=None):
    compensation=compensation_transition(original,compensation)
    if compensation is None:return original.document()
    return json.dumps({'original':json.loads(original.document()),
        'compensation':json.loads(compensation.document())},sort_keys=True,
        separators=(',',':'),allow_nan=False).encode()


def parse_business_input(body):
    def unique(pairs):
        result={}
        for key,value in pairs:
            if key in result:raise ValueError('重复的原开关维护字段。')
            result[key]=value
        return result
    try:
        if not isinstance(body,(str,bytes)) or len(body if isinstance(body,bytes) else body.encode())>16384:
            raise ValueError()
        value=json.loads(body,object_pairs_hook=unique)
        if isinstance(value,dict) and set(value)=={'original','compensation'}:
            original=parse_transition(json.dumps(value['original'],allow_nan=False))
            compensation=parse_transition(json.dumps(value['compensation'],allow_nan=False))
            return original,compensation_transition(original,compensation)
        return parse_transition(body),None
    except (ValueError,TypeError,UnicodeError,OverflowError,RecursionError):
        raise ValueError('原开关维护输入必须绑定封闭的原转换及可选反向转换。') from None


def switch_snapshot(rows,*,headroom=2):
    """Closed typed account identity/flags; no contact or credential material."""
    if headroom not in (0,2) or not isinstance(rows,(list,tuple)) or len(rows)>10000:
        raise ValueError('渠道开关快照超过批准范围。')
    previous=0;result=[]
    for row in rows:
        if not isinstance(row,(tuple,list)) or len(row)!=5:
            raise ValueError('渠道开关快照字段无效。')
        identity,state,receive,send,revision=row
        if (type(identity) is not int or not previous<identity<2**63
                or state not in ('draft','ready','paused')
                or type(receive) is not bool or type(send) is not bool
                or type(revision) is not int or not 0<=revision<2**63-headroom):
            raise ValueError('渠道开关、顺序或配置代次无效。')
        previous=identity
        result.append({'id':identity,'state':state,'receive':receive,'send':send,'revision':revision})
    return result


def parse_business_state(transition,value,*,action='inspect',compensation=None):
    if not isinstance(transition,ReleaseTransition) or action not in ('close','pause','inspect','restore'):
        raise ValueError('原业务维护结果需要固定动作和原升级合同。')
    t=transition;compensation=compensation_transition(t,compensation)
    heads=((t.from_release,t.from_epoch),(t.to_release,t.to_epoch)) if compensation is None else (
        (compensation.to_release,compensation.to_epoch),)
    expected={'schema_version','request_id','installation_id','instance_id','contract_hash',
        'release_digest','epoch','state','snapshot_hash','accounts','replayed'}
    if (not isinstance(value,dict) or set(value)!=expected or type(value['schema_version']) is not int
            or value['schema_version']!=1 or value['request_id']!=t.request_id
            or value['installation_id']!=t.installation_id or value['instance_id']!=t.instance_id
            or value['contract_hash']!=hashlib.sha256(t.document()).hexdigest()
            or type(value['epoch']) is not int or (value['release_digest'],value['epoch']) not in heads
            or value['state'] not in ('not_started','closed','paused','restored') or type(value['replayed']) is not bool
            or action=='inspect' and value['replayed'] is not True
            or action=='close' and value['state']!='closed'
            or action=='pause' and value['state']!='paused'
            or action=='restore' and value['state']!='restored'):
        raise ValueError('业务维护结果不是原请求的明确状态。')
    if value['state']=='not_started':
        if value['snapshot_hash'] is not None or value['accounts'] is not None:
            raise ValueError('未开始的业务维护不能携带已捕获开关。')
    elif (not isinstance(value['snapshot_hash'],str) or not re.fullmatch('[a-f0-9]{64}',value['snapshot_hash'])
            or type(value['accounts']) is not int or not 0<=value['accounts']<=10000):
        raise ValueError('原开关快照结果缺少明确凭据。')
    return dict(value)


class PostgresBusinessMaintenance:
    def __init__(self,connection,transition,*,compensation=None):
        if (not isinstance(connection,psycopg.Connection) or connection.closed
                or connection.autocommit is not True or not isinstance(transition,ReleaseTransition)):
            raise ValueError('业务维护需要原升级合同和独立PG所有者会话。')
        self.connection,self.transition=connection,transition
        self.compensation=compensation_transition(transition,compensation)
        self.fence=self._fence(transition.from_release)
        self.fingerprint=hashlib.sha256(transition.document()).hexdigest()

    def _fence(self,release):
        t=self.transition
        return PostgresInstallFence(self.connection,operation_id=t.installation_id,
            instance_id=t.instance_id,release_digest=release)

    def _head(self,validate_schema):
        t=self.transition
        reverse=self.compensation
        if not callable(validate_schema):raise ValueError('缺少实际迁移历史和物理结构核对。')
        raw=self.connection.execute('SELECT release_digest,epoch FROM siteos_deployment.install_fence WHERE id=1').fetchall()
        heads=((t.from_release,t.from_epoch),(t.to_release,t.to_epoch)) if reverse is None else (
            (reverse.to_release,reverse.to_epoch),)
        if len(raw)!=1 or raw[0] not in heads:
            raise ValueError('业务维护指向的原版本或代次已变化。')
        release,epoch=raw[0];self.fence=self._fence(release)
        if self.fence._record()!=epoch:raise ValueError('原安装执行记录不匹配。')
        native=PostgresReleaseTransition(self.connection,reverse or t)
        initialization=native._public_identity(release)
        self.fence._active_pid=self.connection.info.backend_pid
        try:
            if validate_schema(self.connection)!=t.schema_hash:
                raise ValueError('业务维护的实际数据库结构未匹配原合同。')
        finally:self.fence._active_pid=None
        if reverse is not None or release==t.to_release:
            # A matching version string alone is not this operation's commit.
            native._journal(create=False)
            receipts=native._receipts();stored=receipts.get(t.request_id)
            if (stored!=(t,initialization)
                    or reverse is not None and receipts.get(reverse.request_id)!=(reverse,initialization)):
                raise ValueError('目标版本缺少本次原升级的已提交凭据。')
        return release,epoch,initialization

    def _quiet(self):
        db=self.connection
        # Other roles' backend_type can be NULL to this minimal owner role.
        # Refuse them too; do not mistake restricted activity visibility for
        # proof that a runtime session has disappeared.
        busy=db.execute('''SELECT EXISTS(SELECT 1 FROM pg_stat_activity
            WHERE datname=current_database() AND pid<>pg_backend_pid()
            AND (backend_type='client backend' OR backend_type IS NULL))''').fetchone()[0]
        if busy:raise ValueError('原业务仍有数据库客户端；未接管或终止它们。')
        db.execute('''LOCK TABLE public.identity_serviceinstallation,public.identity_workspace,
            public.conversation_account,public.conversation_delivery_attempt,
            public.identity_mediaupload,public.identity_mediavolume IN ACCESS EXCLUSIVE MODE NOWAIT''')
        busy=db.execute('''SELECT
            EXISTS(SELECT 1 FROM public.conversation_delivery_attempt WHERE status='claimed')
            OR EXISTS(SELECT 1 FROM public.identity_mediaupload WHERE state='writing')
            OR EXISTS(SELECT 1 FROM public.identity_mediavolume WHERE maintenance_id IS NOT NULL)''').fetchone()[0]
        if busy:raise ValueError('尚有在途发送、附件写入或其他维护，未自动取消或重发。')

    def _journal(self,*,create):
        db=self.connection
        metadata=db.execute("SELECT pg_get_userbyid(nspowner)=current_user,obj_description(oid,'pg_namespace') "
            "FROM pg_namespace WHERE nspname='siteos_business_control'").fetchone()
        if metadata is None:
            if not create:return False
            db.execute('CREATE SCHEMA siteos_business_control AUTHORIZATION CURRENT_USER')
            db.execute('REVOKE ALL ON SCHEMA siteos_business_control FROM PUBLIC')
            db.execute("COMMENT ON SCHEMA siteos_business_control IS 'siteos.conversations.business_maintenance.v1'")
            db.execute('''CREATE TABLE siteos_business_control.maintenance (
                request_id uuid PRIMARY KEY,contract jsonb NOT NULL,contract_hash text NOT NULL,
                initialization text NOT NULL,snapshot jsonb NOT NULL,snapshot_hash text NOT NULL,
                restored_release text,restored_epoch bigint)''')
            metadata=(True,MARKER)
        if metadata!=(True,MARKER):raise ValueError('业务维护记录的原归属无法核对。')
        objects=db.execute('''SELECT c.relname,c.relkind,pg_get_userbyid(c.relowner)=current_user,
            c.relpersistence,c.relrowsecurity FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='siteos_business_control' ORDER BY c.relname''').fetchall()
        if objects!=[('maintenance','r',True,'p',False),('maintenance_pkey','i',True,'p',False)]:
            raise ValueError('业务维护记录包含未知对象。')
        columns=db.execute('''SELECT attname,format_type(atttypid,atttypmod),attnotnull FROM pg_attribute
            WHERE attrelid='siteos_business_control.maintenance'::regclass AND attnum>0 AND NOT attisdropped
            ORDER BY attnum''').fetchall()
        if columns!=_COLUMNS:raise ValueError('业务维护记录字段已改变。')
        unsafe=db.execute('''SELECT
            EXISTS(SELECT 1 FROM pg_trigger WHERE tgrelid='siteos_business_control.maintenance'::regclass AND NOT tgisinternal)
            OR EXISTS(SELECT 1 FROM pg_rewrite WHERE ev_class='siteos_business_control.maintenance'::regclass)
            OR EXISTS(SELECT 1 FROM pg_policy WHERE polrelid='siteos_business_control.maintenance'::regclass)
            OR EXISTS(SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='siteos_business_control')
            OR EXISTS(SELECT 1 FROM pg_namespace n,LATERAL aclexplode(coalesce(n.nspacl,acldefault('n',n.nspowner))) a
                WHERE n.nspname='siteos_business_control' AND a.grantee<>n.nspowner)
            OR EXISTS(SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace,
                LATERAL aclexplode(coalesce(c.relacl,acldefault('r',c.relowner))) a
                WHERE n.nspname='siteos_business_control' AND c.relkind='r' AND a.grantee<>c.relowner)
            OR EXISTS(SELECT 1 FROM pg_attrdef WHERE adrelid='siteos_business_control.maintenance'::regclass)
            ''').fetchone()[0]
        constraints=db.execute('''SELECT contype,conkey,condeferrable,condeferred,convalidated,confrelid
            FROM pg_constraint WHERE conrelid='siteos_business_control.maintenance'::regclass AND contype<>'n'
            ORDER BY conname''').fetchall()
        indexes=db.execute('''SELECT indisvalid,indisready,indislive,indisunique,indexprs IS NULL,indpred IS NULL
            FROM pg_index WHERE indrelid='siteos_business_control.maintenance'::regclass''').fetchall()
        if unsafe or constraints!=[('p',[1],False,False,True,0)] or indexes!=[(True,True,True,True,True,True)]:
            raise ValueError('业务维护记录权限、约束或索引已改变。')
        from .business_admission import ensure_admission
        ensure_admission(self.connection,create=create)
        return True

    def _record(self,initialization):
        # Django's connection-level JSONB text loader belongs to ORM JSONField
        # decoding. This native query needs typed JSON without changing that
        # shared connection or accepting JSON scalar strings as objects/arrays.
        with self.connection.cursor() as cursor:
            cursor.adapters.register_loader('jsonb',JsonbLoader)
            rows=cursor.execute('''SELECT request_id::text,contract,contract_hash,initialization,
                snapshot,snapshot_hash,restored_release,restored_epoch FROM siteos_business_control.maintenance
                WHERE request_id=%s''',[self.transition.request_id]).fetchall()
        if not rows:return None
        identity,contract,fingerprint,original,snapshot,digest,release,epoch=rows[0]
        if (identity!=self.transition.request_id or contract!=json.loads(self.transition.document())
                or fingerprint!=self.fingerprint or original!=initialization
                or not isinstance(snapshot,list)
                or any(not isinstance(item,dict) or set(item)!={'id','state','receive','send','revision'} for item in snapshot)):
            raise ValueError('原维护合同或快照已改变。')
        typed=switch_snapshot([(s['id'],s['state'],s['receive'],s['send'],s['revision']) for s in snapshot])
        if typed!=snapshot or digest!=_hash([fingerprint,original,snapshot]):
            raise ValueError('原渠道开关快照凭据不匹配。')
        t=self.transition
        allowed=[(None,None),(t.from_release,t.from_epoch),(t.to_release,t.to_epoch)]
        if self.compensation is not None:allowed.append((self.compensation.to_release,self.compensation.to_epoch))
        if (release,epoch) not in allowed:
            raise ValueError('原维护完成凭据与原版本不匹配。')
        return {'snapshot':snapshot,'snapshot_hash':digest,'restored':None if release is None else (release,epoch)}

    def _accounts(self):
        return switch_snapshot(self.connection.execute('''SELECT id,state,receive_enabled,send_enabled,revision
            FROM public.conversation_account ORDER BY id''').fetchall(),headroom=0)

    def _paused(self,row):
        expected=[{**item,'receive':False,'send':False,'revision':item['revision']+1} for item in row['snapshot']]
        if self._accounts()!=expected:raise ValueError('维护期间渠道配置已变化，未覆盖或重新开启。')

    def _result(self,state,head,row,*,replayed):
        return {'schema_version':1,'request_id':self.transition.request_id,
            'installation_id':self.transition.installation_id,'instance_id':self.transition.instance_id,
            'contract_hash':self.fingerprint,'release_digest':head[0],'epoch':head[1],
            'state':state,'snapshot_hash':row['snapshot_hash'] if row else None,
            'accounts':len(row['snapshot']) if row else None,'replayed':replayed}

    def inspect(self,*,validate_schema):
        try:
            with self.fence._locked(),self.connection.transaction():
                self.connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                head=self._head(validate_schema)
                row=self._record(head[2]) if self._journal(create=False) else None
                if row is not None and row['restored'] is None:self._paused(row)
                if row is not None and row['restored'] is not None and row['restored']!=head[:2]:
                    raise ValueError('维护完成后版本又发生变化，历史凭据不能重开业务。')
                return self._result('not_started' if row is None else 'closed' if row['restored'] is None else 'restored',
                    head,row,replayed=True)
        except psycopg.Error:raise ValueError('原业务维护状态未可靠核对；未修改数据库。') from None

    def _capture(self,head):
        t=self.transition
        if head[:2]!=(t.from_release,t.from_epoch):raise ValueError('不能在升级提交后补造或再次关闭原业务。')
        self._journal(create=True);row=self._record(head[2])
        if row is not None:
            if row['restored'] is not None:raise ValueError('原维护已结束，不能使用旧请求重新暂停。')
            self._paused(row)
            return row,True
        if self.connection.execute('SELECT EXISTS(SELECT 1 FROM siteos_business_control.maintenance WHERE restored_release IS NULL)').fetchone()[0]:
            raise ValueError('已有其他原任务持有业务维护，未接管。')
        snapshot=self._accounts()
        switch_snapshot([(s['id'],s['state'],s['receive'],s['send'],s['revision']) for s in snapshot])
        digest=_hash([self.fingerprint,head[2],snapshot])
        self.connection.execute('''INSERT INTO siteos_business_control.maintenance
            (request_id,contract,contract_hash,initialization,snapshot,snapshot_hash)
            VALUES(%s,%s,%s,%s,%s,%s)''',[t.request_id,Jsonb(json.loads(t.document())),
                self.fingerprint,head[2],Jsonb(snapshot),digest])
        self.connection.execute('UPDATE public.conversation_account SET receive_enabled=false,send_enabled=false,revision=revision+1')
        row=self._record(head[2]);self._paused(row)
        return row,False

    def close(self,*,validate_schema):
        """Capture/close NEW work before drain. Existing attempts keep running."""
        if self.compensation is not None:raise ValueError('反向转换不能再次关闭原业务。')
        try:
            with self.fence._locked(),self.connection.transaction():
                self.connection.execute("SET LOCAL lock_timeout='2s'")
                self.connection.execute('''LOCK TABLE public.identity_serviceinstallation,
                    public.identity_workspace,public.conversation_account IN ACCESS EXCLUSIVE MODE NOWAIT''')
                head=self._head(validate_schema);row,replayed=self._capture(head)
                return self._result('closed',head,row,replayed=replayed)
        except psycopg.Error:raise ValueError('关闭新业务未完成；本次原开关和准入事务已回滚。') from None

    def pause(self,*,validate_schema):
        if self.compensation is not None:raise ValueError('反向转换不能补造或再次暂停原开关。')
        try:
            with self.fence._locked(),self.connection.transaction():
                self.connection.execute("SET LOCAL lock_timeout='2s'")
                self._quiet();head=self._head(validate_schema);row,replayed=self._capture(head)
                return self._result('paused',head,row,replayed=replayed)
        except psycopg.Error:raise ValueError('渠道暂停未完成；本次原开关和凭据事务已回滚。') from None

    def restore(self,*,validate_schema):
        try:
            with self.fence._locked(),self.connection.transaction():
                self.connection.execute("SET LOCAL lock_timeout='2s'")
                self._quiet();head=self._head(validate_schema)
                if not self._journal(create=False):raise ValueError('缺少本次原始开关凭据，未猜测开启渠道。')
                row=self._record(head[2])
                if row is None:raise ValueError('本次维护没有原始开关，未采用其他任务的快照。')
                if row['restored'] is not None:
                    if row['restored']!=head[:2]:raise ValueError('历史恢复已完成，不能接管后续版本。')
                    return self._result('restored',head,row,replayed=True)
                self._paused(row)
                for item in row['snapshot']:
                    self.connection.execute('''UPDATE public.conversation_account SET receive_enabled=%s,
                        send_enabled=%s,revision=revision+1 WHERE id=%s''',[item['receive'],item['send'],item['id']])
                self.connection.execute('''UPDATE siteos_business_control.maintenance
                    SET restored_release=%s,restored_epoch=%s WHERE request_id=%s''',
                    [head[0],head[1],self.transition.request_id])
                return self._result('restored',head,self._record(head[2]),replayed=False)
        except psycopg.Error:raise ValueError('原开关恢复未完成；本次数据库事务已回滚。') from None
