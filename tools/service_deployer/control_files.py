"""Standard-library-only bounded deployment file/owner checks."""
import os
from pathlib import Path
import stat
from .storage import _checked_directory


def checked_file(path, *, private=False, trusted=False, limit=256 * 1024):
    path = Path(path)
    _checked_directory(path.parent)
    row = path.lstat()
    if (not path.is_absolute() or not stat.S_ISREG(row.st_mode) or row.st_nlink != 1 or row.st_size > limit
            or (private and os.name == 'posix' and (row.st_mode & 0o077 or row.st_uid != os.getuid()))):
        raise ValueError('部署文件不是受控的普通文件，或权限过宽。')
    if os.name == 'posix' and (private or trusted):
        owners = {0, os.getuid()}
        if trusted and (row.st_uid not in owners or row.st_mode & 0o022):
            raise ValueError('部署信任材料不能由其他身份改写。')
        for parent in path.parents:
            info = parent.stat()
            safe_sticky = info.st_uid == 0 and info.st_mode & stat.S_ISVTX
            if info.st_uid not in owners or (info.st_mode & 0o022 and not safe_sticky):
                raise ValueError('部署秘密或信任材料的上级目录不安全。')
    return path, row


def file_bytes(path, *, private=False, trusted=False, limit=256 * 1024):
    path, _ = checked_file(path, private=private, trusted=trusted, limit=limit)
    return path.read_bytes()
