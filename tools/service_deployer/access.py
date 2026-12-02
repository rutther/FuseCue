"""One-use installation access and restart-persistent, expiring sessions."""
import hashlib
import secrets
import time
import uuid


class AccessDenied(ValueError):
    pass


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


class InstallerAccess:
    def __init__(self, store):
        self.store = store
        with store._write() as db:
            db.execute('CREATE TABLE IF NOT EXISTS access_gate (id INTEGER PRIMARY KEY CHECK(id=1), token_hash TEXT NOT NULL, consumed INTEGER NOT NULL DEFAULT 0)')
            db.execute('CREATE TABLE IF NOT EXISTS access_session (token_hash TEXT PRIMARY KEY, expires REAL NOT NULL)')
            db.execute('''CREATE TABLE IF NOT EXISTS maintenance_grant (
                id TEXT PRIMARY KEY,token_hash TEXT NOT NULL UNIQUE,expires REAL NOT NULL,
                created REAL NOT NULL,actor_uid INTEGER NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('issued','consumed','revoked')))''')
            db.execute('CREATE TABLE IF NOT EXISTS maintenance_session (token_hash TEXT PRIMARY KEY,grant_id TEXT NOT NULL)')

    def issue_maintenance(self, *, actor_uid):
        """Trusted local deployment identity only; deliberately no HTTP/RPC API."""
        if type(actor_uid) is not int or not 0 <= actor_uid < 2**31:
            raise ValueError('部署身份无效。')
        token, identity, now = secrets.token_urlsafe(48), str(uuid.uuid4()), time.time()
        with self.store._write() as db:
            if db.execute("SELECT count(*) FROM maintenance_grant WHERE state='issued' AND expires>?", (now,)).fetchone()[0] >= 5:
                raise AccessDenied('尚未使用的维护凭据过多，请先撤销或等待过期。')
            db.execute('INSERT INTO maintenance_grant VALUES(?,?,?,?,?,?)',
                       (identity, _hash(token), now + 600, now, actor_uid, 'issued'))
        return {'id': identity, 'token': token, 'expires_at': now + 600}

    def revoke_maintenance(self):
        with self.store._write() as db:
            db.execute('DELETE FROM access_session WHERE token_hash IN (SELECT token_hash FROM maintenance_session)')
            db.execute('DELETE FROM maintenance_session')
            db.execute("UPDATE maintenance_grant SET state='revoked' WHERE state!='revoked'")

    def logout(self, token):
        if not isinstance(token, str) or len(token) > 500:
            return
        with self.store._write() as db:
            db.execute('DELETE FROM access_session WHERE token_hash=?', (_hash(token),))
            db.execute('DELETE FROM maintenance_session WHERE token_hash=?', (_hash(token),))

    def configure(self, token):
        if not isinstance(token, str) or len(token) < 40:
            raise ValueError('初始化凭据必须为高熵部署秘密。')
        with self.store._write() as db:
            row = db.execute('SELECT token_hash FROM access_gate WHERE id=1').fetchone()
            if row and not secrets.compare_digest(row['token_hash'], _hash(token)):
                raise AccessDenied('初始化凭据与现有安装状态不匹配。')
            db.execute('INSERT OR IGNORE INTO access_gate(id,token_hash) VALUES(1,?)', (_hash(token),))

    def unlock(self, token):
        if not isinstance(token, str) or len(token) > 500:
            raise AccessDenied('初始化凭据无效或已使用。')
        session = secrets.token_urlsafe(48)
        with self.store._write() as db:
            row = db.execute('SELECT * FROM access_gate WHERE id=1').fetchone()
            now = time.time()
            db.execute('DELETE FROM access_session WHERE expires<=?', (now,))
            # Expiry ends login, not a later-issued Root maintenance grant.
            # Keep this hash-only origin until acknowledged revocation/logout
            # so the local maintenance CLI can still select old Root bindings.
            if row is not None and not row['consumed'] and secrets.compare_digest(row['token_hash'], _hash(token)):
                db.execute('UPDATE access_gate SET consumed=1 WHERE id=1')
                expires = now + 8 * 3600
            else:
                grant = db.execute("SELECT id FROM maintenance_grant WHERE token_hash=? AND state='issued' AND expires>?",
                                   (_hash(token), now)).fetchone()
                if grant is None:
                    raise AccessDenied('部署访问凭据无效、已使用或已过期。')
                db.execute("UPDATE maintenance_grant SET state='consumed' WHERE id=?", (grant['id'],))
                db.execute('INSERT INTO maintenance_session VALUES(?,?)', (_hash(session), grant['id']))
                expires = now + 3600
            db.execute('INSERT INTO access_session VALUES(?,?)', (_hash(session), expires))
        return session

    def allowed(self, token):
        if not isinstance(token, str) or len(token) > 500:
            return False
        with self.store._write() as db:
            return db.execute('SELECT 1 FROM access_session WHERE token_hash=? AND expires>?', (_hash(token), time.time())).fetchone() is not None
