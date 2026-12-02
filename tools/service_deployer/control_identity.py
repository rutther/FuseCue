"""Owned non-login OS identity for the installer Web, distinct from business."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from .control_files import checked_file, file_bytes
from .storage import _checked_directory


def account_name(instance_id):
    if not isinstance(instance_id, str) or not re.fullmatch('[A-Za-z0-9._-]{1,100}', instance_id):
        raise ValueError('安装实例标识无效。')
    return 'scvweb-' + hashlib.sha256(instance_id.encode()).hexdigest()[:12]


class SystemAccounts:
    def __init__(self, runner=subprocess.run):
        if os.name != 'posix' or os.geteuid() != 0:
            raise ValueError('安装控制面的OS身份准备要求Linux部署管理员。')
        import pwd
        import grp
        self.pwd, self.grp, self.runner = pwd, grp, runner

    def user(self, name):
        try:
            row = self.pwd.getpwnam(name)
        except KeyError:
            return None
        return {'name': row.pw_name, 'uid': row.pw_uid, 'gid': row.pw_gid, 'comment': row.pw_gecos,
                'shell': row.pw_shell, 'home': row.pw_dir,
                'groups': sorted(set(os.getgrouplist(row.pw_name, row.pw_gid)) - {row.pw_gid})}

    def group(self, name):
        try:
            row = self.grp.getgrnam(name)
        except KeyError:
            return None
        return {'name': row.gr_name, 'gid': row.gr_gid, 'members': row.gr_mem}

    def used_ids(self):
        return ({row.pw_uid for row in self.pwd.getpwall()}, {row.gr_gid for row in self.grp.getgrall()})

    def _run(self, args):
        checked_file(Path(args[0]).resolve(), trusted=True, limit=16 * 1024**2)
        try:
            result = self.runner(args, capture_output=True, timeout=30,
                env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LANG': 'C'})
        except (OSError, subprocess.TimeoutExpired):
            raise ValueError('独立安装身份准备不可用或超时。') from None
        if result.returncode:
            raise ValueError('独立安装身份准备未完成，已保留归属记录。')
        return result

    def create_group(self, name, gid):
        self._run(['/usr/sbin/groupadd', '--system', '--gid', str(gid), name])

    def create_user(self, row):
        self._run(['/usr/sbin/useradd', '--system', '--no-create-home', '--no-log-init',
            '--uid', str(row['uid']), '--gid', row['name'], '--home-dir', row['home'],
            '--shell', row['shell'], '--comment', row['comment'], '--password', '!', row['name']])

    def locked(self, name):
        row = self._run(['/usr/bin/passwd', '--status', name]).stdout.decode().split()
        return len(row) >= 2 and row[:2] == [name, 'L']


def ensure_identity(record_path, *, instance_id, owner_id, forbidden_ids, accounts=None):
    record_path = Path(record_path)
    _checked_directory(record_path.parent)
    name = account_name(instance_id)
    if (not isinstance(owner_id, str) or not re.fullmatch('[a-f0-9]{64}', owner_id)
            or not isinstance(forbidden_ids, (set, frozenset)) or any(type(value) is not int for value in forbidden_ids)):
        raise ValueError('安装身份归属或隔离标识无效。')
    accounts = accounts or SystemAccounts()
    expected = {'schema_version': 1, 'instance_id': instance_id, 'owner_id': owner_id, 'name': name,
                'comment': 'SiteOS installer ' + owner_id[:16], 'home': '/nonexistent', 'shell': '/usr/sbin/nologin'}
    if record_path.exists() or record_path.is_symlink():
        row = json.loads(file_bytes(record_path, private=True, limit=8192))
        if (not isinstance(row, dict) or set(row) != {*expected, 'uid', 'gid'}
                or any(row[key] != value for key, value in expected.items())
                or any(type(row[key]) is not int or not 20000 <= row[key] <= 29999
                       or row[key] in forbidden_ids for key in ('uid', 'gid'))):
            raise ValueError('已有安装身份记录不属于当前实例。')
    else:
        if accounts.user(name) is not None or accounts.group(name) is not None:
            raise ValueError('已有同名OS身份来源不明，未接管。')
        used_users, used_groups = accounts.used_ids()
        available = set(range(20000, 30000)) - used_users - used_groups - forbidden_ids
        if not available:
            raise ValueError('没有可用的隔离安装身份编号。')
        identity = min(available)
        row = {**expected, 'uid': identity, 'gid': identity}
        descriptor = os.open(record_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            json.dump(row, stream, sort_keys=True, separators=(',', ':'))
            stream.flush()
            os.fsync(stream.fileno())
        # Recheck ownership/parents before any privileged account command.
        file_bytes(record_path, private=True, limit=8192)
    group, user = accounts.group(name), accounts.user(name)
    used_users, used_groups = accounts.used_ids()
    if group is None:
        if row['gid'] in used_groups:
            raise ValueError('记录的安装组编号已被其他身份使用。')
        accounts.create_group(name, row['gid'])
    elif group != {'name': name, 'gid': row['gid'], 'members': []}:
        raise ValueError('独立安装组与归属记录不一致。')
    if user is None:
        if row['uid'] in used_users:
            raise ValueError('记录的安装用户编号已被其他身份使用。')
        accounts.create_user(row)
    else:
        if (any(user.get(key) != row[key] for key in ('name', 'uid', 'gid', 'comment', 'shell', 'home'))
                or user.get('groups', [])):
            raise ValueError('独立安装用户身份或权限与记录不一致。')
    actual = accounts.user(name)
    if (actual is None or any(actual.get(key) != row[key] for key in ('name', 'uid', 'gid', 'comment', 'shell', 'home'))
            or actual.get('groups', []) or not accounts.locked(name)):
        raise ValueError('独立安装用户未达到无登录及权限隔离要求。')
    return row
