"""Privately approved, pre-existing empty restore roots. Never creates/cleans.

An approval and inode snapshot are not capacity reservations or SQL emptiness
proof. The trusted executor must recheck before writing and fence created PG.
"""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import time

from .network_policy import validate_policy
from .restore_contract import _instance, _uuid
from .storage import StorageRegistry


ROLES = {'database', 'media', 'temporary', 'control'}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _trusted_root(path):
    if os.name != 'posix':
        return
    for parent in (path, *path.parents):
        info = parent.stat()
        safe_sticky_ancestor = parent != path and info.st_uid == 0 and info.st_mode & stat.S_ISVTX
        if info.st_uid not in {0, os.getuid()} or (info.st_mode & 0o022 and not safe_sticky_ancestor):
            raise ValueError('恢复目标或上级目录可被其他身份改写，未写入私有材料。')


class RestoreTargets:
    def __init__(self, rows, *, source_instance):
        if not isinstance(rows, dict) or len(rows) > 16 or not _instance(source_instance):
            raise ValueError('恢复目标批准清单无效。')
        self.rows = json.loads(json.dumps(rows, allow_nan=False))
        slots, paths = set(), []
        for target, row in self.rows.items():
            if (not isinstance(target, str) or not re.fullmatch('[A-Za-z0-9_-]{1,80}', target)
                    or not isinstance(row, dict) or set(row) - {'label', 'deployment_id', 'approval_id', 'expires_at',
                        'roots', 'database_connection', 'network_policy'}
                    or {'label', 'deployment_id', 'approval_id', 'expires_at', 'roots', 'database_connection'} - set(row)
                    or not isinstance(row['label'], str) or not 1 <= len(row['label'].strip()) <= 160
                    or not _instance(row['deployment_id']) or row['deployment_id'] == source_instance
                    or row['deployment_id'] in slots or not _uuid(row['approval_id'])
                    or type(row['expires_at']) not in (int, float) or not math.isfinite(row['expires_at'])
                    or not isinstance(row['database_connection'], str)
                    or not re.fullmatch('[A-Za-z0-9_-]{1,80}', row['database_connection'])
                    or not isinstance(row['roots'], dict) or set(row['roots']) != ROLES):
                raise ValueError('恢复目标的批准身份或用途无效。')
            slots.add(row['deployment_id'])
            if 'network_policy' in row:
                row['network_policy'] = validate_policy(row['network_policy'])
            for value in row['roots'].values():
                if (not isinstance(value, str) or not Path(value).is_absolute() or '..' in Path(value).parts
                        or any(char in value for char in ',\r\n\0')):
                    raise ValueError('恢复存储只能来自私有批准的绝对目录。')
                path = Path(value)
                if any(path.is_relative_to(other) or other.is_relative_to(path) for other in paths):
                    raise ValueError('恢复目标各用途及各槽位目录不得重叠。')
                paths.append(path)

    def catalog(self):
        return [{'id': key, **{name: row[name] for name in ('label', 'deployment_id', 'expires_at')}}
                for key, row in sorted(self.rows.items())]

    def snapshot(self, target_id, *, excluded_paths=()):
        if not isinstance(target_id, str) or target_id not in self.rows:
            raise ValueError('恢复目标不在部署管理员批准范围。')
        row, now = self.rows[target_id], time.time()
        if row['expires_at'] <= now:
            raise ValueError('恢复目标批准已过期。')
        storage = StorageRegistry(row['deployment_id'], row['roots'])
        roots = {}
        physical = set()
        other_targets = [Path(value) for key, approved in self.rows.items() if key != target_id
                         for value in approved['roots'].values()]
        source_paths = [Path(value) for value in excluded_paths]
        # Source resources have private data/postgres children. A bind alias
        # must not bypass the lexical parent exclusion even when that child is
        # currently empty. No recursive scan or writes are needed.
        excluded_physical = other_targets + [candidate for path in source_paths
                                            for candidate in (path, path / 'data', path / 'postgres')]
        for role, path in storage.roots.items():
            _trusted_root(path)
            if any(path.is_relative_to(Path(other)) or Path(other).is_relative_to(path) for other in excluded_paths):
                raise ValueError('恢复目标与源部署资源重叠。')
            sample = storage.preflight(storage.discover(role), required_bytes=0)
            identity = (sample.device, sample.inode)
            if identity in physical:
                raise ValueError('不同恢复用途指向同一物理目录。')
            physical.add(identity)
            for other in excluded_physical:
                try:
                    info = other.stat()
                except OSError:
                    continue
                if (info.st_dev, info.st_ino) == identity:
                    raise ValueError('恢复目标与其他目标或源资源存在物理目录别名。')
            with os.scandir(path) as children:
                if next(children, None) is not None:
                    raise ValueError('恢复目标不是空目录，未清理或覆盖。')
            roots[role] = {key: getattr(sample, key) for key in ('path', 'device', 'inode', 'mount_id')}
        return {'target_id': target_id, 'deployment_id': row['deployment_id'], 'approval_id': row['approval_id'],
                'expires_at': min(row['expires_at'], now + 300), 'policy_digest': _digest(row), 'roots': roots,
                'database_connection': row['database_connection'], 'network_policy': row.get('network_policy')}

    def verify(self, snapshot, *, excluded_paths=()):
        if (not isinstance(snapshot, dict) or type(snapshot.get('expires_at')) not in (int, float)
                or not math.isfinite(snapshot['expires_at']) or snapshot['expires_at'] <= time.time()):
            raise ValueError('恢复空目标准入检查已过期。')
        fresh = self.snapshot(snapshot.get('target_id'), excluded_paths=excluded_paths)
        if set(snapshot) != set(fresh) or any(snapshot[key] != fresh[key] for key in fresh if key != 'expires_at'):
            raise ValueError('恢复目标批准、目录身份或挂载已变化。')
        return fresh

    def verify_owned(self,snapshot,*,reattachment=None):
        """Existing-resource check, never permission to allocate a new target.

        Original resource intents/CIDs must ALSO be authenticated by the
        caller. Admission expiry cannot turn an existing task into a new one.
        """
        if not isinstance(snapshot,dict) or snapshot.get('target_id') not in self.rows:
            raise ValueError('原恢复目标不在当前私有范围。')
        row=self.rows[snapshot['target_id']]
        if snapshot.get('policy_digest')!=_digest(row):raise ValueError('原恢复目标批准策略已变化。')
        registry=StorageRegistry(row['deployment_id'],row['roots'])
        if (snapshot.get('deployment_id')!=row['deployment_id'] or snapshot.get('approval_id')!=row['approval_id']
                or set(snapshot.get('roots',{}))!=ROLES):
            raise ValueError('原恢复目标槽位或批准身份已变化。')
        for role,expected in snapshot['roots'].items():
            path=registry.roots[role];_trusted_root(path)
            sample=registry.preflight(registry.discover(role),required_bytes=0)
            actual={key:getattr(sample,key) for key in ('path','device','inode','mount_id')}
            matches=expected==actual
            if not matches and reattachment is not None and expected.get('path')==sample.path:
                from .storage_reattachment_state import historical_identity_matches
                coordinator,identity,contract_hash=reattachment
                matches=historical_identity_matches(coordinator,owner_kind='restore',owner_id=identity,
                    contract_hash=contract_hash,role=role,target=snapshot['target_id'],path=sample.path,
                    deployment_id=snapshot['deployment_id'],
                    historical={key:expected[key] for key in ('device','inode','mount_id')},
                    actual={key:actual[key] for key in ('device','inode','mount_id')})
            if not matches:
                raise ValueError('原恢复目标目录或挂载已变化。')
        return snapshot
