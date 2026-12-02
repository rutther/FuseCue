"""Root-issued, revocable, closed maintenance scope; no web issuing endpoint.

The web may redeem a one-use ticket, never mint authority from identity hashes.
Each grant has a distinct Root-derived binding so renewal cannot revive a
revoked worker. All checks accept the caller's existing journal transaction.
"""
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import time
import uuid

from .application_versions import ApplicationVersions
from .backup_requests import _encoded
from .coordinator import InstallCoordinator


ACTIONS=frozenset(('upgrade','rollback','inspect','continue','compensate','cleanup','restore_business'))


def _digest(value):return isinstance(value,str) and re.fullmatch('[a-f0-9]{64}',value) is not None


def _root():
    if os.name=='posix' and os.geteuid()!=0:
        raise PermissionError('维护授权签发和管理要求本机Root身份。')


def _scope(value):
    if (not isinstance(value,dict) or set(value)!={'deployment_id','head_fingerprint','source_release',
            'target_release','original_id','actions'}
            or not isinstance(value['deployment_id'],str) or re.fullmatch('[A-Za-z0-9._-]{1,100}',value['deployment_id']) is None
            or any(not _digest(value[key]) for key in ('head_fingerprint','source_release','target_release'))
            or not isinstance(value['actions'],list) or not value['actions']
            or any(not isinstance(action,str) or action not in ACTIONS for action in value['actions'])
            or len(set(value['actions']))!=len(value['actions'])):
        raise ValueError('维护授权范围需要明确部署、版本、指针和固定动作。')
    original=value['original_id']
    if original is not None and (not isinstance(original,str) or str(uuid.UUID(original))!=original):
        raise ValueError('维护授权原操作身份无效。')
    return {**value,'actions':sorted(value['actions'])}


class UpgradeAuthority:
    def __init__(self,coordinator):
        if not isinstance(coordinator,InstallCoordinator):raise ValueError('授权需要同一Root部署控制器。')
        self.coordinator,self.store=coordinator,coordinator.store
        self.versions=ApplicationVersions(coordinator)
        with self.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS upgrade_authority_grant(
                id TEXT PRIMARY KEY,token_hash TEXT NOT NULL UNIQUE,document TEXT NOT NULL,authentication TEXT NOT NULL,
                binding_doc TEXT,binding_auth TEXT,actor_digest TEXT,session_digest TEXT,
                state_doc TEXT NOT NULL,state_auth TEXT NOT NULL)''')
            db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS upgrade_authority_binding
                ON upgrade_authority_grant(actor_digest,session_digest) WHERE binding_doc IS NOT NULL''')
            db.execute('''CREATE TABLE IF NOT EXISTS upgrade_authority_operation(
                grant_id TEXT NOT NULL,operation_id TEXT NOT NULL,document TEXT NOT NULL,authentication TEXT NOT NULL,
                PRIMARY KEY(grant_id,operation_id))''')

    def _mac(self,purpose,value):
        return hmac.digest(self.coordinator.key,b'upgrade-authority-'+purpose+b'-v1\0'+_encoded(value),'sha256').hex()

    def _signed(self,document,authentication,purpose):
        try:
            if (not isinstance(document,str) or len(document.encode())>65536 or not isinstance(authentication,str)
                    or not hmac.compare_digest(authentication,self._mac(purpose,{'document':document}))):raise ValueError()
            value=json.loads(document)
            if not isinstance(value,dict) or _encoded(value).decode()!=document:raise ValueError()
            return value
        except (ValueError,TypeError,KeyError):
            raise PermissionError('维护授权证据无法认证。') from None

    def _read(self,row):
        if row is None:raise PermissionError('没有有效的Root维护授权。')
        row=dict(row)
        value=self._signed(row['document'],row['authentication'],b'grant')
        state=self._signed(row['state_doc'],row['state_auth'],b'state')
        try:
            scope=_scope(value['scope'])
            if (set(value)!={'schema_version','id','token_hash','scope','scope_hash','issued_at','expires_at','issuer_uid'}
                    or type(value['schema_version']) is not int or value['schema_version']!=1
                    or value['id']!=row['id'] or value['token_hash']!=row['token_hash']
                    or scope!=value['scope'] or value['scope_hash']!=hashlib.sha256(_encoded(scope)).hexdigest()
                    or set(state)!={'grant_id','grant_auth','state','updated_at','source','actor_uid'}
                    or state['grant_id']!=row['id'] or state['grant_auth']!=row['authentication']
                    or state['state'] not in ('issued','bound','revoked')
                    or state['source'] not in ('root-issue','redeem','root-revoke','client-revoke')
                    or type(state['actor_uid']) is not int or not 0<=state['actor_uid']<2**31
                    or any(type(value[k]) not in (int,float) or not math.isfinite(value[k]) for k in ('issued_at','expires_at'))
                    or not 60<=value['expires_at']-value['issued_at']<=3600):raise ValueError()
            binding=None
            if row['binding_doc'] is not None:
                binding=self._signed(row['binding_doc'],row['binding_auth'],b'binding')
                if (set(binding)!={'grant_id','grant_auth','client_uid','actor_hint','session_hint','actor_digest','session_digest'}
                        or binding['grant_id']!=row['id'] or binding['grant_auth']!=row['authentication']
                        or row['actor_digest']!=binding['actor_digest'] or row['session_digest']!=binding['session_digest']):raise ValueError()
            elif any(row[k] is not None for k in ('binding_auth','actor_digest','session_digest')):raise ValueError()
            if (state['state']=='issued' and binding is not None) or (state['state']=='bound' and binding is None):raise ValueError()
        except (ValueError,TypeError,KeyError):
            raise PermissionError('维护授权身份、范围或状态无效。') from None
        return {**row,'input':value,'scope':scope,'state':state['state'],'binding':binding}

    def _state(self,db,row,state,*,source,actor_uid):
        value={'grant_id':row['id'],'grant_auth':row['authentication'],'state':state,'updated_at':time.time(),
               'source':source,'actor_uid':actor_uid}
        doc=_encoded(value).decode()
        db.execute('UPDATE upgrade_authority_grant SET state_doc=?,state_auth=? WHERE id=?',
                   [doc,self._mac(b'state',{'document':doc}),row['id']])

    def issue(self,scope,*,duration=1800):
        """Trusted deployment CLI only. Never register this as a web/RPC action."""
        _root();scope=_scope(scope)
        if type(duration) is not int or not 60<=duration<=3600:raise ValueError('维护授权时限无效。')
        identity=str(uuid.uuid4());token=secrets.token_urlsafe(48);now=time.time()
        value={'schema_version':1,'id':identity,'token_hash':hashlib.sha256(token.encode()).hexdigest(),
               'scope':scope,'scope_hash':hashlib.sha256(_encoded(scope)).hexdigest(),
               'issued_at':now,'expires_at':now+duration,'issuer_uid':os.geteuid() if os.name=='posix' else 0}
        doc=_encoded(value).decode();auth=self._mac(b'grant',{'document':doc})
        state=_encoded({'grant_id':identity,'grant_auth':auth,'state':'issued','updated_at':now,
                        'source':'root-issue','actor_uid':value['issuer_uid']}).decode()
        with self.store._write() as db:
            db.execute('INSERT INTO upgrade_authority_grant(id,token_hash,document,authentication,state_doc,state_auth) VALUES(?,?,?,?,?,?)',
                       [identity,value['token_hash'],doc,auth,state,self._mac(b'state',{'document':state})])
        return {'id':identity,'token':token,'expires_at':value['expires_at'],'scope_hash':value['scope_hash']}

    def redeem(self,token,*,client_uid,actor_hint,session_hint):
        if (not isinstance(token,str) or not 40<=len(token)<=256 or type(client_uid) is not int or not 0<=client_uid<2**31
                or not _digest(actor_hint) or not _digest(session_hint)):
            raise PermissionError('Root维护凭据或客户端绑定无效。')
        with self.store._write() as db:
            row=self._read(db.execute('SELECT * FROM upgrade_authority_grant WHERE token_hash=?',
                                     [hashlib.sha256(token.encode()).hexdigest()]).fetchone())
            self._live(row)
            base={'grant_id':row['id'],'grant_auth':row['authentication'],'client_uid':client_uid,
                  'actor_hint':actor_hint,'session_hint':session_hint}
            binding={**base,'actor_digest':self._mac(b'actor',base),'session_digest':self._mac(b'session',base)}
            if row['binding'] is not None and row['binding']!=binding:
                raise PermissionError('Root维护凭据已绑定其他会话或客户端。')
            if row['binding'] is None:
                doc=_encoded(binding).decode()
                db.execute('UPDATE upgrade_authority_grant SET binding_doc=?,binding_auth=?,actor_digest=?,session_digest=? WHERE id=?',
                           [doc,self._mac(b'binding',{'document':doc}),binding['actor_digest'],binding['session_digest'],row['id']])
                self._state(db,row,'bound',source='redeem',actor_uid=client_uid)
        return {'grant_id':row['id'],'actor_digest':binding['actor_digest'],'session_digest':binding['session_digest'],
                'expires_at':row['input']['expires_at'],'scope_hash':row['input']['scope_hash']}

    @staticmethod
    def _live(row):
        now=time.time()
        if row['state']=='revoked' or not row['input']['issued_at']<=now<row['input']['expires_at']:
            raise PermissionError('Root维护授权已撤销或过期。')

    def revoke(self,identity):
        _root()
        with self.store._write() as db:
            row=self._read(db.execute('SELECT * FROM upgrade_authority_grant WHERE id=?',[identity]).fetchone())
            if row['state']!='revoked':
                self._state(db,row,'revoked',source='root-revoke',actor_uid=os.geteuid() if os.name=='posix' else 0)

    def _client(self,db,identity,client_uid,actor_hint,session_hint):
        if (type(client_uid) is not int or not 0<=client_uid<2**31
                or not _digest(actor_hint) or not _digest(session_hint)):
            raise PermissionError('维护客户端绑定无效。')
        row=self._read(db.execute('SELECT * FROM upgrade_authority_grant WHERE id=?',[identity]).fetchone())
        binding=row['binding']
        if (binding is None or (binding['client_uid'],binding['actor_hint'],binding['session_hint'])!=
                (client_uid,actor_hint,session_hint)):
            raise PermissionError('维护凭据不属于此客户端和会话。')
        return row

    def binding(self,identity,*,client_uid,actor_hint,session_hint):
        with self.store._write() as db:
            row=self._client(db,identity,client_uid,actor_hint,session_hint)
            self._live(row)
            if row['state']!='bound':raise PermissionError('Root维护授权未绑定。')
            return {'grant_id':row['id'],'actor_digest':row['actor_digest'],'session_digest':row['session_digest'],
                    'expires_at':row['input']['expires_at'],'scope_hash':row['input']['scope_hash']}

    def revoke_client(self,identity,*,client_uid,actor_hint,session_hint):
        with self.store._write() as db:
            row=self._client(db,identity,client_uid,actor_hint,session_hint)
            if row['state']!='revoked':
                self._state(db,row,'revoked',source='client-revoke',actor_uid=client_uid)
            return {'grant_id':identity,'state':'revoked'}

    def revoke_client_session(self,*,client_uid,actor_hint,session_hint,ticket_hashes=None):
        """Revoke exact captured tickets, including a redemption still in flight.

        Omitted hashes preserve the original bound-session API. A provided
        batch is restrictive: it never revokes a later, different ticket or
        another peer's binding. Issued unbound tickets can be cancelled by
        their pre-recorded digest before a late redeem reaches this transaction.
        """
        if (type(client_uid) is not int or not 0<=client_uid<2**31
                or not _digest(actor_hint) or not _digest(session_hint)):
            raise PermissionError('维护客户端绑定无效。')
        if ticket_hashes is not None and (not isinstance(ticket_hashes,list)
                or len(ticket_hashes)>100 or any(not _digest(v) for v in ticket_hashes)):
            raise ValueError('待撤销凭据摘要批次无效。')
        count=0
        with self.store._write() as db:
            if ticket_hashes is None:
                rows=db.execute('SELECT * FROM upgrade_authority_grant WHERE binding_doc IS NOT NULL').fetchall()
            elif ticket_hashes:
                hashes=sorted(set(ticket_hashes))
                rows=db.execute('SELECT * FROM upgrade_authority_grant WHERE token_hash IN ('+
                    ','.join('?' for _ in hashes)+')',hashes).fetchall()
            else:rows=[]
            for raw in rows:
                row=self._read(raw);binding=row['binding']
                if ((binding is None or (binding['client_uid'],binding['actor_hint'],binding['session_hint'])
                        ==(client_uid,actor_hint,session_hint)) and row['state']!='revoked'):
                    self._state(db,row,'revoked',source='client-revoke',actor_uid=client_uid)
                    count+=1
        return {'state':'revoked','count':count}

    def require_binding(self,db,version,actor_digest,session_digest):
        if not _digest(actor_digest) or not _digest(session_digest):raise PermissionError('Root维护绑定无效。')
        row=self._read(db.execute('SELECT * FROM upgrade_authority_grant WHERE actor_digest=? AND session_digest=?',
                                 [actor_digest,session_digest]).fetchone())
        self._live(row)
        if row['state']!='bound' or row['scope']['deployment_id']!=version.deployment_id:
            raise PermissionError('Root维护授权不属于此部署。')
        if self.versions._fingerprint(version)==row['scope']['head_fingerprint']:
            if version.release_digest!=row['scope']['source_release']:raise PermissionError('原版本不符。')
            return row
        operation=db.execute('SELECT document,authentication FROM upgrade_authority_operation WHERE grant_id=? AND operation_id=?',
                             [row['id'],version.generation_id]).fetchone()
        if operation is not None:
            value=self._signed(operation['document'],operation['authentication'],b'operation')
            if (value['grant_id']==row['id'] and value['grant_auth']==row['authentication']
                    and value['operation_id']==version.generation_id
                    and version.previous_hash==row['scope']['head_fingerprint']
                    and version.release_digest==value['result_release']):return row
        raise PermissionError('维护指针已变化，不能扩大原授权范围。')

    def require_intent(self,db,version,actor_digest,session_digest,*,action,target_release,original_id=None):
        row=self.require_binding(db,version,actor_digest,session_digest);scope=row['scope']
        owns_original=original_id==scope['original_id']
        if (not owns_original and scope['original_id'] is None and original_id is not None
                and action in ('inspect','continue','compensate','cleanup','restore_business')):
            original=db.execute('SELECT document,authentication FROM upgrade_authority_operation WHERE grant_id=? AND operation_id=?',
                                [row['id'],original_id]).fetchone()
            if original is not None:
                value=self._signed(original['document'],original['authentication'],b'operation')
                owns_original=(value['grant_id']==row['id'] and value['grant_auth']==row['authentication']
                               and value['operation_id']==original_id)
        if action not in scope['actions'] or not owns_original:
            raise PermissionError('维护动作或原操作不在批准范围。')
        if action in ('cleanup','restore_business'):
            if target_release!=version.release_digest:raise PermissionError('收尾版本不符。')
        elif (target_release!=scope['target_release'] or self.versions._fingerprint(version)!=scope['head_fingerprint']):
            raise PermissionError('维护目标或原指针不在批准范围。')
        return row

    def bind_operation(self,db,version,actor_digest,session_digest,operation_id,*,action,target_release,original_id=None):
        row=self.require_intent(db,version,actor_digest,session_digest,action=action,target_release=target_release,original_id=original_id)
        if action not in ('upgrade','rollback','continue','compensate'):
            raise PermissionError('此动作不能发布业务版本。')
        if not isinstance(operation_id,str) or str(uuid.UUID(operation_id))!=operation_id:
            raise ValueError('维护操作身份无效。')
        value={'grant_id':row['id'],'grant_auth':row['authentication'],'operation_id':operation_id,
               'action':action,'result_release':row['scope']['source_release'] if action=='compensate' else row['scope']['target_release']}
        doc=_encoded(value).decode();auth=self._mac(b'operation',{'document':doc})
        previous=db.execute('SELECT document,authentication FROM upgrade_authority_operation WHERE grant_id=? AND operation_id=?',
                            [row['id'],operation_id]).fetchone()
        if previous is not None and tuple(previous)!=(doc,auth):
            prior=self._signed(previous['document'],previous['authentication'],b'operation')
            if (action=='continue' and prior['action'] in ('upgrade','rollback')
                    and {k:v for k,v in prior.items() if k!='action'}=={k:v for k,v in value.items() if k!='action'}):return
            raise PermissionError('维护操作绑定不能覆盖。')
        db.execute('INSERT OR IGNORE INTO upgrade_authority_operation VALUES(?,?,?,?)',[row['id'],operation_id,doc,auth])
