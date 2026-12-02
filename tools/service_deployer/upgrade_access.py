"""Installer sessions reference Root grants, never substitute for them.

Only grant IDs, credential hashes and binding digests live in the web ledger.
Root still checks its own revocation/expiry/scope before each worker effect.
Read-only task history retains its original identity after a grant expires.
"""
import hmac
import re
import time
from django.views.decorators.debug import sensitive_variables

from .access import _hash


def _hints(value):
    if (not isinstance(value, dict) or set(value) != {'actor_hint','session_hint'}
            or any(not isinstance(v,str) or re.fullmatch('[a-f0-9]{64}',v) is None for v in value.values())):
        raise ValueError('安装维护会话绑定无效。')
    return value


class InstallerUpgradeBindings:
    def __init__(self, access, client):
        self.access, self.client, self.store = access, client, access.store
        with self.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS installer_upgrade_binding(
                login_hash TEXT PRIMARY KEY,grant_id TEXT NOT NULL UNIQUE,ticket_hash TEXT NOT NULL,
                actor_hint TEXT NOT NULL,session_hint TEXT NOT NULL,
                actor_digest TEXT NOT NULL,session_digest TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS installer_upgrade_exchange(
                login_hash TEXT PRIMARY KEY,epoch INTEGER NOT NULL,
                actor_hint TEXT NOT NULL,session_hint TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS installer_upgrade_ticket(
                login_hash TEXT NOT NULL,ticket_hash TEXT NOT NULL,epoch INTEGER NOT NULL,
                PRIMARY KEY(login_hash,ticket_hash))''')
            db.execute('CREATE TABLE IF NOT EXISTS installer_upgrade_revoking(login_hash TEXT PRIMARY KEY)')

    @staticmethod
    def _login(token):
        if not isinstance(token,str) or not 40 <= len(token) <= 500:
            raise ValueError('安装维护登录无效。')
        return _hash(token)

    @staticmethod
    def _live(db, login_hash):
        row = db.execute('SELECT expires FROM access_session WHERE token_hash=?',[login_hash]).fetchone()
        if row is None or row['expires'] <= time.time():
            raise ValueError('安装维护登录已结束。')

    @staticmethod
    def _same_hints(row, hints):
        if any(not hmac.compare_digest(row[key],hints[key]) for key in hints):
            raise ValueError('升级授权不属于此安装会话。')

    @staticmethod
    def _binding(row):
        return {key:row[key] for key in ('actor_digest','session_digest')}

    @sensitive_variables()
    def _call(self, action, row, **extra):
        if self.client is None:
            from .agent_rpc import AgentUnavailable
            raise AgentUnavailable('Root维护代理未连接。')
        return self.client.call('upgrade_authority_'+action,
            {key:row[key] for key in ('actor_hint','session_hint')} | extra)

    def binding(self, login, hints, *, write=False):
        login_hash, hints = self._login(login), _hints(hints)
        with self.store._write() as db:
            self._live(db,login_hash)
            if write and db.execute('SELECT 1 FROM installer_upgrade_revoking WHERE login_hash=?',[login_hash]).fetchone():
                raise ValueError('维护授权撤销待完成，不能提交新操作。')
            found = db.execute('SELECT * FROM installer_upgrade_binding WHERE login_hash=?',[login_hash]).fetchone()
            row = dict(found) if found else None
        if row is None:
            if write:
                raise ValueError('请先兑换此部署的Root维护凭据。')
            return {'actor_digest':hints['actor_hint'], 'session_digest':hints['session_hint']}
        self._same_hints(row,hints)
        binding = self._binding(row)
        if write:
            actual = self._call('binding',row,grant_id=row['grant_id'])
            if (actual.get('grant_id') != row['grant_id']
                    or any(actual.get(key) != value for key,value in binding.items())):
                raise ValueError('Root维护绑定发生变化。')
        return binding

    @sensitive_variables()
    def redeem(self, login, hints, token):
        login_hash, hints = self._login(login), _hints(hints)
        if not isinstance(token,str) or not 40 <= len(token) <= 256:
            raise ValueError('维护凭据格式无效。')
        ticket_hash = _hash(token)
        with self.store._write() as db:
            self._live(db,login_hash)
            if db.execute('SELECT 1 FROM installer_upgrade_revoking WHERE login_hash=?',[login_hash]).fetchone():
                raise ValueError('请先完成原维护授权撤销，再兑换凭据。')
            exchange = db.execute('SELECT * FROM installer_upgrade_exchange WHERE login_hash=?',[login_hash]).fetchone()
            if exchange is None:
                db.execute('INSERT INTO installer_upgrade_exchange VALUES(?,0,?,?)',
                           [login_hash,hints['actor_hint'],hints['session_hint']])
                exchange_epoch = 0
            else:
                self._same_hints(exchange,hints)
                exchange_epoch = exchange['epoch']
            ticket = db.execute('SELECT epoch FROM installer_upgrade_ticket WHERE login_hash=? AND ticket_hash=?',
                                [login_hash,ticket_hash]).fetchone()
            if ticket is not None and ticket['epoch'] != exchange_epoch:
                raise ValueError('此待兑换凭据已被撤销，请取得新凭据。')
            db.execute('INSERT OR IGNORE INTO installer_upgrade_ticket VALUES(?,?,?)',
                       [login_hash,ticket_hash,exchange_epoch])
            previous = db.execute('SELECT * FROM installer_upgrade_binding WHERE login_hash=?',[login_hash]).fetchone()
            if previous is not None:
                self._same_hints(previous,hints)
                if not hmac.compare_digest(previous['ticket_hash'],ticket_hash):
                    raise ValueError('请先撤销当前维护授权，再兑换另一份凭据。')
        if previous is not None:
            return self.binding(login,hints,write=True)
        bound = self._call('redeem',hints,token=token)
        row = dict(hints, login_hash=login_hash, ticket_hash=ticket_hash,
                   grant_id=bound['grant_id'], **self._binding(bound))
        try:
            with self.store._write() as db:
                self._live(db,login_hash)
                epoch = db.execute('SELECT epoch FROM installer_upgrade_exchange WHERE login_hash=?',[login_hash]).fetchone()
                if epoch is None or epoch['epoch'] != exchange_epoch:
                    raise ValueError('兑换期间维护授权已撤销；未登记此凭据。')
                current = db.execute('SELECT * FROM installer_upgrade_binding WHERE login_hash=?',[login_hash]).fetchone()
                if current is None:
                    db.execute('INSERT INTO installer_upgrade_binding VALUES(?,?,?,?,?,?,?)',
                        [row[key] for key in ('login_hash','grant_id','ticket_hash','actor_hint','session_hint',
                                             'actor_digest','session_digest')])
                elif dict(current) != row:
                    raise ValueError('安装会话已有另一份维护授权。')
        except BaseException:
            self._call('revoke',row,grant_id=row['grant_id'])
            raise
        return self._binding(row)

    def _revoke_rows(self, rows):
        for row in rows:
            result = self._call('revoke',row,grant_id=row['grant_id'])
            if result != {'grant_id':row['grant_id'], 'state':'revoked'}:
                raise ValueError('Root尚未确认授权撤销，登录和绑定记录已保留。')

    def _revoke_exchanges(self, rows):
        for row in rows:
            result = self._call('revoke_session',row)
            if (not isinstance(result,dict) or set(result) != {'state','count'}
                    or result['state'] != 'revoked' or type(result['count']) is not int or result['count'] < 0):
                raise ValueError('Root尚未确认会话授权撤销，兑换记录已保留。')

    def _prepare_revoke(self,db,login_hash):
        db.execute('INSERT OR IGNORE INTO installer_upgrade_revoking VALUES(?)',[login_hash])
        db.execute('UPDATE installer_upgrade_exchange SET epoch=epoch+1 WHERE login_hash=?',[login_hash])
        rows=[dict(row) for row in db.execute('SELECT * FROM installer_upgrade_binding WHERE login_hash=?',[login_hash])]
        exchanges=[dict(row) for row in db.execute('SELECT * FROM installer_upgrade_exchange WHERE login_hash=?',[login_hash])]
        return {'login_hash':login_hash,'bindings':rows,'exchanges':exchanges,
                'epoch':exchanges[0]['epoch'] if exchanges else None}

    def _finish_revoke(self,db,prepared,*,close=False):
        login_hash=prepared['login_hash']
        current=db.execute('SELECT epoch FROM installer_upgrade_exchange WHERE login_hash=?',[login_hash]).fetchone()
        if (current['epoch'] if current else None)!=prepared['epoch']:
            raise ValueError('维护撤销代次发生变化，请查回原记录。')
        db.execute('DELETE FROM installer_upgrade_binding WHERE login_hash=?',[login_hash])
        db.execute('DELETE FROM installer_upgrade_revoking WHERE login_hash=?',[login_hash])
        if close:
            for table in ('installer_upgrade_exchange','installer_upgrade_ticket','access_session','maintenance_session'):
                column='login_hash' if table.startswith('installer_upgrade_') else 'token_hash'
                db.execute('DELETE FROM '+table+' WHERE '+column+'=?',[login_hash])

    def _remote_revoke(self,prepared):
        self._revoke_rows(prepared['bindings'])
        self._revoke_exchanges(prepared['exchanges'])

    def revoke(self, login):
        with self.store._write() as db:
            prepared=self._prepare_revoke(db,self._login(login))
        self._remote_revoke(prepared)
        with self.store._write() as db:
            self._finish_revoke(db,prepared)

    def logout(self, login):
        if not isinstance(login,str) or not 40 <= len(login) <= 500:
            return
        with self.store._write() as db:
            prepared=self._prepare_revoke(db,self._login(login))
        self._remote_revoke(prepared)
        with self.store._write() as db:
            self._finish_revoke(db,prepared,close=True)

    def revoke_maintenance(self):
        with self.store._write() as db:
            logins=[row['token_hash'] for row in db.execute('SELECT token_hash FROM maintenance_session')]
            prepared=[self._prepare_revoke(db,login) for login in logins]
            # Fence currently issued login credentials at the same cutoff.
            # A new administrator-issued credential after this commit is new
            # authority, not silently deleted without a matching Root revoke.
            db.execute("UPDATE maintenance_grant SET state='revoked' WHERE state!='revoked'")
        for item in prepared:
            self._remote_revoke(item)
        with self.store._write() as db:
            for item in prepared:
                self._finish_revoke(db,item,close=True)
