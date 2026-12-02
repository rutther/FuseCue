"""Maintenance journal survives an absent/restored conversations database.

Same private installer control store and SQLite write lock; no secrets in rows.
Running/failed work is never silently reclaimed or rerun after process death.
"""
import hashlib
import json
import re
import secrets
import time
import uuid
from .state import InstallConflict


class MaintenanceStore:
    def __init__(self, store):
        self.store = store
        with store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS maintenance_operation(
                id TEXT PRIMARY KEY, request_key TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
                plan TEXT NOT NULL, state TEXT NOT NULL, phase TEXT NOT NULL,
                epoch INTEGER NOT NULL DEFAULT 0, token_hash TEXT, updated_at REAL NOT NULL)''')
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_maintenance ON maintenance_operation((1)) WHERE state!='succeeded'")

    def create(self, kind, key, plan):
        with self.store._write() as db:
            return self._create(db, kind, key, plan)

    def _create(self, db, kind, key, plan):
        """Same transaction as a trusted controller's nonsecret request binding."""
        if kind not in ('backup', 'restore', 'media_recovery') or not re.fullmatch('[A-Za-z0-9_-]{1,100}', key):
            raise ValueError('维护类型或请求标识无效。')
        if (not isinstance(plan, dict) or set(plan) not in ({'instance_id'}, {'instance_id', 'request_digest'})
                or (kind == 'media_recovery' and 'request_digest' not in plan)
                or not re.fullmatch('[A-Za-z0-9._-]{1,100}', plan['instance_id'])
                or ('request_digest' in plan and not re.fullmatch('[a-f0-9]{64}', plan['request_digest']))):
            raise ValueError('维护计划只接受实例标识，不接受秘密。')
        body = json.dumps(plan, sort_keys=True)
        row = db.execute('SELECT * FROM maintenance_operation WHERE request_key=?', (key,)).fetchone()
        if row:
            if row['kind'] != kind or row['plan'] != body:
                raise InstallConflict('维护请求对应了不同计划。')
            return self._public(row)
        if db.execute("SELECT 1 FROM operation WHERE status IN ('queued','running','needs_recovery')").fetchone():
            raise InstallConflict('安装正在执行或等待恢复。')
        if db.execute("SELECT 1 FROM maintenance_operation WHERE state!='succeeded'").fetchone():
            raise InstallConflict('已有维护任务，必须核对原任务。')
        identity = str(uuid.uuid4())
        db.execute("INSERT INTO maintenance_operation VALUES(?,?,?,?,'queued','queued',0,NULL,?)",
                   (identity, key, kind, body, time.time()))
        return self._public(db.execute('SELECT * FROM maintenance_operation WHERE id=?', (identity,)).fetchone())

    @staticmethod
    def _public(row):
        if row is None:
            raise InstallConflict('维护任务不存在。')
        return {key: row[key] for key in ('id', 'kind', 'state', 'phase', 'epoch', 'updated_at')}

    def get(self, identity):
        with self.store._write() as db:
            return self._public(db.execute('SELECT * FROM maintenance_operation WHERE id=?', (identity,)).fetchone())

    def _claim(self, identity, expected, phase, *, expected_epoch=None):
        if expected_epoch is not None and (type(expected_epoch) is not int or not 1 <= expected_epoch < 2**63 - 1):
            raise ValueError('原维护执行代次无效。')
        token = secrets.token_urlsafe(32)
        condition = '' if expected_epoch is None else ' AND epoch=?'
        values = [phase, hashlib.sha256(token.encode()).hexdigest(), time.time(), identity, expected]
        if expected_epoch is not None:
            values.append(expected_epoch)
        with self.store._write() as db:
            changed = db.execute('''UPDATE maintenance_operation SET state='running',phase=?,epoch=epoch+1,
                token_hash=?,updated_at=? WHERE id=? AND state=?''' + condition, values).rowcount
            if changed != 1:
                raise InstallConflict('原维护任务不能自动重新执行。')
        return token

    def claim(self, identity):
        return self._claim(identity, 'queued', 'preflight')

    def claim_activation(self, identity, *, expected_epoch=None):
        return self._claim(identity, 'awaiting_activation', 'activate_local_writes', expected_epoch=expected_epoch)

    def claim_unstarted_backup(self, identity):
        """Only after explicit adapter proof; never from an automatic poll."""
        if self.get(identity)['kind'] != 'backup':
            raise InstallConflict('此任务不是待核对的备份。')
        return self._claim(identity, 'needs_recovery', 'resume_unstarted')

    def phase(self, identity, token, phase, *, state='running'):
        with self.store._write() as db:
            self._phase(db, identity, token, phase, state=state)

    def _phase(self, db, identity, token, phase, *, state='running'):
        if state not in ('running', 'needs_recovery', 'awaiting_activation', 'awaiting_cutover', 'succeeded') or not re.fullmatch('[a-z_]{1,48}', phase):
            raise ValueError('维护阶段无效。')
        changed = db.execute('''UPDATE maintenance_operation SET state=?,phase=?,updated_at=?
            WHERE id=? AND token_hash=? AND state='running' ''',
            (state, phase, time.time(), identity, hashlib.sha256(token.encode()).hexdigest())).rowcount
        if changed != 1:
            raise InstallConflict('维护执行代次已失效。')
