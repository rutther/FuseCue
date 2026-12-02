"""Root-authenticated prepared manifest, not recovered key material."""
import hmac
import json
import sqlite3

from .backup_archive import HEADER_LIMIT
from .backup_requests import _encoded,_identity
from .state import InstallConflict


def _fingerprint(coordinator,input_hash,epoch,binding_hash,document):
    return hmac.digest(coordinator.key,b'restore-manifest-v1\0'+_encoded({
        'input_hash':input_hash,'resource_epoch':epoch,'binding_hash':binding_hash,'manifest_doc':document}),'sha256').hex()


def record_manifest(context,prepared):
    context.current();document=_encoded(prepared.manifest).decode()
    if len(document.encode())>HEADER_LIMIT:raise ValueError('认证恢复清单超过限额。')
    fingerprint=_fingerprint(context.coordinator,context.row['input_hash'],context.resource_epoch,prepared.binding.digest(),document)
    with context.store._write() as db:
        context._current(db)
        db.execute('''CREATE TABLE IF NOT EXISTS restore_manifest(request_id TEXT PRIMARY KEY,resource_epoch INTEGER NOT NULL,
            binding_hash TEXT NOT NULL,manifest_doc TEXT NOT NULL,fingerprint TEXT NOT NULL)''')
        old=db.execute('SELECT * FROM restore_manifest WHERE request_id=?',[context.request_id]).fetchone()
        if old is not None:
            if (old['resource_epoch'],old['binding_hash'],old['manifest_doc'],old['fingerprint'])!=(
                    context.resource_epoch,prepared.binding.digest(),document,fingerprint):
                raise InstallConflict('原认证恢复清单已变化，未覆盖。')
        else:
            db.execute('INSERT INTO restore_manifest VALUES(?,?,?,?,?)',
                [context.request_id,context.resource_epoch,prepared.binding.digest(),document,fingerprint])


def read_manifest(requests,request_id,binding):
    identity=_identity(request_id)
    if binding.restore_request_id!=identity:raise InstallConflict('认证清单不属于原恢复任务。')
    try:
        with requests.store._write() as db:
            original=requests._authenticated(db.execute('SELECT * FROM restore_request WHERE id=?',[identity]).fetchone())
            row=db.execute('SELECT * FROM restore_manifest WHERE request_id=?',[identity]).fetchone()
    except sqlite3.Error:
        raise InstallConflict('原恢复缺少持久认证清单，未重新执行还原。') from None
    if (row is None or row['binding_hash']!=binding.digest() or len(row['manifest_doc'].encode())>HEADER_LIMIT
            or not hmac.compare_digest(row['fingerprint'],_fingerprint(requests.coordinator,original['input_hash'],
                row['resource_epoch'],row['binding_hash'],row['manifest_doc']))):
        raise InstallConflict('原认证恢复清单或绑定无法核验。')
    return json.loads(row['manifest_doc'])
