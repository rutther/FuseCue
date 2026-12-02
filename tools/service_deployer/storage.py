"""Target-side read-only storage inventory and short-lived preflight snapshots.

Roots are deployment configuration, not browser-supplied paths. Preflight is a
check, not a reservation or an atomic guarantee for later filesystem writes.
The executor must hold target handles / revalidate again when creating data.
"""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import time
import sys
import uuid


class StorageError(ValueError):
    pass


def capacity_ledger(root,host_id,**kwargs):
    # Keep bootstrap inventory imports independent of the durable ledger.
    from .capacity import CapacityLedger
    return CapacityLedger(root,host_id,**kwargs)


def prepare_temporary_directory(storage, operation, owner_id, *, uid=None, gid=None):
    """An explicit selected mount; retained on failure/uninstall, never OS fallback."""
    plan = operation['plan']
    if (plan['instance_id'] != storage.target_instance or not isinstance(owner_id, str)
            or not re.fullmatch('[a-f0-9]{64}', owner_id)):
        raise StorageError('临时文件部署身份无效。')
    target = plan['storage']['temporary']
    snapshot = storage.discover(target)
    if plan.get('storage_identity', {}).get(target) != {
            field: getattr(snapshot, field) for field in ('device', 'inode', 'mount_id')}:
        raise StorageError('临时文件存储根或挂载已变化，未写入替代目录。')
    storage.preflight(snapshot, required_bytes=0)
    directory = storage.roots[target] / ('siteos-cv-temporary-' + hashlib.sha256(plan['instance_id'].encode()).hexdigest()[:24])
    marker = {'instance_id': plan['instance_id'], 'owner_id': owner_id, 'purpose': 'temporary'}
    if directory.exists() or directory.is_symlink():
        _checked_directory(directory)
        path = directory / 'owner.json'
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 2048:
            raise StorageError('临时文件目录没有有效归属，未覆盖。')
        try:
            existing = json.loads(path.read_text(encoding='utf-8'))
        except (ValueError, UnicodeError):
            raise StorageError('临时文件目录归属无效，未覆盖。') from None
        if existing != marker:
            raise StorageError('临时文件目录不属于当前部署，未覆盖。')
        return _checked_directory(directory / 'data')
    directory.mkdir(mode=0o755)
    fd = os.open(directory / 'owner.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        json.dump(marker, stream)
        stream.flush()
        os.fsync(stream.fileno())
    data = directory / 'data'
    data.mkdir(mode=0o700)
    if uid is not None and gid is not None and hasattr(os, 'chown'):
        os.chown(data, uid, gid)
    return data


@dataclass(frozen=True)
class StorageSnapshot:
    target_instance: str
    target_id: str
    path: str
    device: int
    inode: int
    mount_id: str
    total_bytes: int
    free_bytes: int
    available_inodes: int | None
    read_only: bool | None
    writable_by_agent: bool
    sampled_at: float


def _checked_directory(path):
    if not path.is_absolute():
        raise StorageError('存储根必须是绝对路径。')
    for candidate in [path, *path.parents]:
        if candidate.is_symlink() or (hasattr(candidate, 'is_junction') and candidate.is_junction()):
            raise StorageError('存储根不能经过符号链接或目录联接。')
    if not path.is_dir():
        raise StorageError('存储根尚未挂载或不是可访问的目录。')
    return path


def _mount_record(path, text):
    """Resolve the visible tree, including overmounts hiding old descendants."""
    path=PurePosixPath(path)
    if path.anchor!='/' or not isinstance(text,str) or len(text)>8*1024**2:
        raise StorageError('主机挂载清单无效。')
    records={};children={}
    def kernel_name(value):
        value=re.sub(chr(92)*2+'([0-7]{3})',lambda m:chr(int(m[1],8)),value)
        if '\0' in value:raise StorageError('主机挂载名称无效。')
        return value
    def pathname(value):
        value=kernel_name(value)
        result=PurePosixPath(value)
        if result.anchor!='/' or '\0' in value or '..' in result.parts:
            raise StorageError('主机挂载路径无效。')
        return str(result)
    for line in text.splitlines():
        if not line:continue
        fields=line.split()
        if (len(fields)<10 or '-' not in fields[6:] or fields.index('-',6)>len(fields)-4
                or not re.fullmatch('[1-9][0-9]*',fields[0])
                or not re.fullmatch('[0-9]+',fields[1])
                or not re.fullmatch('[0-9]+:[0-9]+',fields[2]) or fields[0] in records):
            raise StorageError('主机挂载清单无效或重复。')
        row={'id':fields[0],'parent':fields[1],'device':fields[2],
             'root':kernel_name(fields[3]),'point':pathname(fields[4])}
        records[row['id']]=row
        children.setdefault(row['parent'],[]).append(row)
        if len(records)>65536:raise StorageError('主机挂载清单超出限制。')
    roots=[row for row in records.values() if row['point']=='/' and
           (row['parent'] not in records or row['parent']==row['id'])]
    if len(roots)!=1:raise StorageError('无法唯一核对主机根挂载。')
    current=roots[0];visited=set()
    while True:
        if current['id'] in visited:raise StorageError('主机挂载关系循环。')
        visited.add(current['id'])
        candidates=[]
        for row in children.get(current['id'],[]):
            if row['id']==current['id']:continue
            point=PurePosixPath(row['point'])
            if point==path or point in path.parents:
                parent=PurePosixPath(current['point'])
                if parent!=point and parent not in point.parents:
                    raise StorageError('主机挂载关系不一致。')
                candidates.append(row)
        if not candidates:return current
        depth=min(len(PurePosixPath(row['point']).parts) for row in candidates)
        visible=[row for row in candidates if len(PurePosixPath(row['point']).parts)==depth]
        if len(visible)!=1:raise StorageError('主机挂载层叠关系不明确。')
        current=visible[0]


def _proc_text(path, limit):
    with path.open('r',encoding='utf-8') as stream:body=stream.read(limit+1)
    if len(body)>limit:raise StorageError('主机挂载元数据超出限制。')
    return body


def _linux_mount_id(path, *, proc=Path('/proc')):
    """Host-PID1 identity survives systemd's per-process readonly bind mounts.

    The agent stays in its protected namespace. A pinned/foreign directory
    that differs from PID1's view is refused rather than silently adopted.
    Old numeric snapshots are deliberately not rewritten or auto-migrated.
    """
    try:
        if not path.is_absolute() or path.anchor!='/':raise ValueError()
        def observe():
            boot=_proc_text(proc/'sys/kernel/random/boot_id',80).strip()
            if str(uuid.UUID(boot))!=boot:raise ValueError()
            namespace=(proc/'1/ns/mnt').stat().st_ino
            if namespace<=0:raise ValueError()
            local=path.stat();host=(proc/'1/root'/path.relative_to('/')).stat()
            if (local.st_dev,local.st_ino)!=(host.st_dev,host.st_ino):
                raise StorageError('代理视图与主机目标目录不同，拒绝使用被替换或仍被固定的挂载。')
            row=_mount_record(PurePosixPath(path.as_posix()),_proc_text(proc/'1/mountinfo',8*1024**2))
            if row['device']!=f'{os.major(host.st_dev)}:{os.minor(host.st_dev)}':raise ValueError()
            return boot,namespace,row['id'],row['device'],row['root'],row['point'],local.st_dev,local.st_ino
        before=observe();after=observe()
        if before!=after:raise StorageError('核对期间主机挂载发生变化，请重新检查。')
        body='\0'.join(str(value) for value in before[:6]).encode('utf-8')
        return 'h2:'+hashlib.sha256(body).hexdigest()
    except (OSError,ValueError,UnicodeError):
        raise StorageError('无法可靠核对主机挂载身份，请检查部署权限、主机视图和目标目录。') from None


def _mount_id(path):
    if sys.platform!='linux':return ''
    return _linux_mount_id(path)


class StorageRegistry:
    def __init__(self, target_instance, roots):
        if not isinstance(target_instance, str) or not re.fullmatch(r'[A-Za-z0-9._-]{1,100}', target_instance):
            raise StorageError('需要有效的目标实例身份。')
        self.target_instance = target_instance
        self.roots = {}
        for key, value in roots.items():
            if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', key):
                raise StorageError('存储目标标识无效。')
            path = _checked_directory(Path(value))
            self.roots[key] = path

    def discover(self, target_id):
        if target_id not in self.roots:
            raise StorageError('存储目标不在允许范围。')
        try:
            path = _checked_directory(self.roots[target_id])
            stat = path.stat()
            usage = shutil.disk_usage(path)
            fs = os.statvfs(path) if hasattr(os, 'statvfs') else None
            return StorageSnapshot(self.target_instance, target_id, str(path), stat.st_dev, stat.st_ino,
                _mount_id(path), usage.total, usage.free,
                fs.f_favail if fs else None,
                bool(fs.f_flag & getattr(os, 'ST_RDONLY', 1)) if fs else None,
                os.access(path, os.W_OK | os.X_OK), time.time())
        except OSError as error:
            raise StorageError('无法读取此目标的存储状态。') from error

    def preflight(self, snapshot, *, required_bytes, reserve_bytes=0, required_inodes=0):
        if (not isinstance(snapshot, StorageSnapshot) or snapshot.target_instance != self.target_instance
                or not 0 <= time.time() - snapshot.sampled_at <= 300):
            raise StorageError('存储检查已过期或属于另一目标实例。')
        if any(type(n) is not int or n < 0 for n in [required_bytes, reserve_bytes, required_inodes]):
            raise StorageError('需要有效的空间及文件数量估算。')
        current = self.discover(snapshot.target_id)
        if (current.path, current.device, current.inode, current.mount_id) != (
                snapshot.path, snapshot.device, snapshot.inode, snapshot.mount_id):
            raise StorageError('存储根或挂载已变化，请重新选择。')
        if current.read_only or not current.writable_by_agent:
            raise StorageError('存储目标只读或部署身份没有写入权限。')
        if required_bytes + reserve_bytes > current.free_bytes:
            raise StorageError('存储空间不足，无法保留安装所需余量。')
        if required_inodes and current.available_inodes is not None and required_inodes > current.available_inodes:
            raise StorageError('存储目标可用文件节点不足。')
        return current

    def inventory(self):
        """Do not add free capacity across snapshots sharing the same device."""
        return tuple(self.discover(key) for key in sorted(self.roots))
