"""Pinned read-only view of an existing private deployment control database.

No schema initialization, directory creation, agent lease, source worker or
write-capable SQLite connection. The context name matches trusted metadata
readers; query_only and mode=ro reject any accidental write rather than ignore it.
"""
from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import stat

from .restore_targets import _trusted_root
from .state import InstallStore, InstallConflict
from .storage import _checked_directory


class ReadOnlyControlStore:
    _public=staticmethod(InstallStore._public)
    get=InstallStore.get

    def __init__(self,root):
        self.root=Path(root)
        if not self.root.is_absolute():raise ValueError('来源控制目录必须为批准的绝对路径。')
        _trusted_root(self.root);_checked_directory(self.root)
        self.path=self.root/'install.sqlite3'
        self._pinned=self._identity()

    def _identity(self):
        _checked_directory(self.root)
        info=self.path.lstat()
        root=self.root.stat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_size<1
                or (os.name=='posix' and (root.st_uid!=0 or root.st_mode&0o077
                    or info.st_uid!=0 or info.st_mode&0o022))):
            raise InstallConflict('来源控制记录不是已有的私有普通数据库。')
        return (root.st_dev,root.st_ino,info.st_dev,info.st_ino,info.st_uid,info.st_gid,stat.S_IMODE(info.st_mode))

    @contextmanager
    def _write(self):
        if self._identity()!=self._pinned:raise InstallConflict('原来源控制文件已被替换。')
        db=sqlite3.connect(self.path.as_uri()+'?mode=ro',uri=True,timeout=10)
        db.row_factory=sqlite3.Row
        try:
            db.execute('PRAGMA query_only=ON');db.execute('BEGIN')
            yield db
            if self._identity()!=self._pinned:raise InstallConflict('读取期间原来源控制文件被替换。')
            db.commit()
        except BaseException:
            db.rollback();raise
        finally:db.close()
