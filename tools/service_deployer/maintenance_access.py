"""Local deployment-identity maintenance access; never an HTTP/RPC endpoint.

New one-use ten-minute credentials are written exclusively to a private file.
The original bootstrap credential and existing service data are not reset.
"""
import os
from pathlib import Path

from .access import InstallerAccess
from .control_files import checked_file
from .state import InstallStore


def _access(config_path):
    from .launch import web_configuration
    config_path = Path(config_path)
    checked_file(config_path, private=True)
    config = web_configuration(config_path)
    root = Path(config['state_root'])
    if not root.is_dir() or root.is_symlink() or not (root / 'install.sqlite3').is_file():
        raise ValueError('没有原安装访问记录，不能通过维护命令新建或重置安装。')
    if os.name == 'posix' and (root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077):
        raise ValueError('维护命令必须由此安装面板的本机部署身份运行。')
    checked_file(root / 'install.sqlite3', private=True)
    return InstallerAccess(InstallStore(root))


def issue_from_config(config_path, output_path):
    config_path, output_path = Path(config_path), Path(output_path)
    access = _access(config_path)
    if (not output_path.is_absolute() or output_path.parent != config_path.parent
            or output_path.name in ('.', '..')):
        raise ValueError('维护凭据必须保存到安装面板配置所在私有目录的新文件。')
    # O_EXCL rejects both ordinary collisions and symlinks before issuing any
    # grant. The exact configuration identity already owns the parent folder.
    descriptor = os.open(output_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(descriptor, 'w', encoding='ascii') as stream:
        grant = access.issue_maintenance(actor_uid=os.getuid() if os.name == 'posix' else 0)
        stream.write(grant['token'] + '\n')
        stream.flush()
        os.fsync(stream.fileno())
    return {'id': grant['id'], 'expires_at': grant['expires_at'], 'credential_file': str(output_path)}


def revoke_from_config(config_path):
    from .agent_rpc import AgentClient
    from .launch import web_configuration
    from .upgrade_access import InstallerUpgradeBindings
    access = _access(config_path)
    config = web_configuration(Path(config_path))
    InstallerUpgradeBindings(access,AgentClient(config['agent_socket'])).revoke_maintenance()
    return {'maintenance_access': 'revoked'}
