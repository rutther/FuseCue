"""Host telemetry only. Both the Linux sampler and Django use this store contract."""
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

DEFAULT_ROOT = Path('/var/lib/siteos-host-monitor')
INTERVALS = (5, 15, 30, 60)
HOURS = (1, 6, 24)
FIELDS = ('cpu', 'memory', 'read', 'write', 'receive', 'send')


def connection(path, mode='ro'):
    return sqlite3.connect(path.as_uri() + '?mode=' + mode, uri=True, timeout=3)


def initialize(root):
    with closing(connection(root/'settings'/'policy.db', 'rwc')) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS policy (id INTEGER PRIMARY KEY, revision INTEGER, interval INTEGER, hours INTEGER, sampling_revision INTEGER, changed REAL)')
        db.execute('INSERT OR IGNORE INTO policy VALUES(1,1,5,1,1,0)')
        db.execute('CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY, ts INTEGER, actor INTEGER, description TEXT)')
    with closing(connection(root/'samples.db', 'rwc')) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS samples (ts INTEGER PRIMARY KEY, interval INTEGER, cpu REAL, memory REAL, read INTEGER, write INTEGER, receive INTEGER, send INTEGER)')
        db.execute('CREATE TABLE IF NOT EXISTS latest (id INTEGER PRIMARY KEY, body TEXT)')


def read_policy(db):
    row = db.execute('SELECT revision,interval,hours,sampling_revision,changed FROM policy WHERE id=1').fetchone()
    return dict(zip(('revision','interval','hours','sampling_revision','changed'), row))


def policy(root):
    with closing(connection(root/'settings'/'policy.db')) as db:
        return read_policy(db)


class Conflict(ValueError):
    pass


def configure(root, revision, interval, hours, actor):
    if type(revision) is not int or type(interval) is not int or interval not in INTERVALS or type(hours) is not int or hours not in HOURS:
        raise ValueError('采样设置无效。')
    with closing(connection(root/'settings'/'policy.db', 'rw')) as db, db:
        db.execute('BEGIN IMMEDIATE')
        old = read_policy(db)
        if old['revision'] != revision:
            raise Conflict('设置已被其他窗口更新。请重新打开设置。')
        if (interval, hours) != (old['interval'], old['hours']):
            changed = interval != old['interval']
            now = time.time()
            db.execute('UPDATE policy SET revision=revision+1,interval=?,hours=?,sampling_revision=sampling_revision+?,changed=? WHERE id=1',
                       (interval,hours,int(changed),now if changed else old['changed']))
            message = f"采样 {old['interval']} → {interval} 秒，历史 {old['hours']} → {hours} 小时"
            db.execute('INSERT INTO audit(ts,actor,description) VALUES(?,?,?)',(int(now),actor,message))
            db.execute('DELETE FROM audit WHERE id NOT IN (SELECT id FROM audit ORDER BY id DESC LIMIT 200)')
        return read_policy(db)


def audit(root):
    with closing(connection(root/'settings'/'policy.db')) as db:
        return [dict(ts=ts,actor=actor,description=detail) for ts,actor,detail in
                db.execute('SELECT ts,actor,description FROM audit ORDER BY id DESC LIMIT 30')]


def record(db, sample, hours):
    with db:
        db.execute('INSERT OR REPLACE INTO samples VALUES(?,?,?,?,?,?,?,?)',
                   (sample['ts'],sample['interval'],*(sample[k] for k in FIELDS)))
        db.execute('INSERT OR REPLACE INTO latest VALUES(1,?)',(json.dumps(sample, separators=(',',':')),))
        db.execute('DELETE FROM samples WHERE ts < ?', (sample['ts']-hours*3600,))


def series(root, minutes, now=None):
    now = int(time.time() if now is None else now)
    config = policy(root)
    with closing(connection(root/'samples.db')) as db:
        db.execute('BEGIN')
        row = db.execute('SELECT body FROM latest WHERE id=1').fetchone()
        latest = json.loads(row[0]) if row else None
        points = [dict(zip(('ts','interval',*FIELDS),r)) for r in db.execute(
            'SELECT ts,interval,cpu,memory,read,write,receive,send FROM samples WHERE ts BETWEEN ? AND ? ORDER BY ts',
            (now-minutes*60, now))]
    actual = latest['interval'] if latest else config['interval']
    applied = bool(latest and latest['sampling_revision']==config['sampling_revision'] and actual==config['interval'])
    deadline = latest['ts']+3*actual if latest else 0
    if latest and not applied and config['changed'] <= deadline:
        deadline = max(deadline, config['changed']+config['interval']+2)
    return dict(now=now, interval=actual, requested_interval=config['interval'],
                sampling_revision=config['sampling_revision'], applied=applied, latest=latest, points=points,
                status='waiting' if not latest else 'stale' if now>deadline else 'live', policy=config)
