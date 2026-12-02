"""Bounded local Unix-socket RPC with Linux peer UID authentication.

This is not an unauthenticated network/remote-agent protocol. The web process
has only the socket and its own access state, never the Docker socket/vault key.
"""
import os
from pathlib import Path
import socket
import socketserver
import struct
import threading
from .state import InstallConflict
from .storage import _checked_directory

from .control_protocol import (MAX_FRAME, AgentUnavailable, AgentRejected,
                               Client, encode_frame as _encode, read_frame as _read)


class AgentClient(Client):
    """Keep the install engine's public exception contract over the shared wire."""
    def call(self, method, values):
        try:
            return super().call(method, values)
        except AgentRejected as error:
            if error.code == 'conflict':
                raise InstallConflict('安装操作冲突或记录不存在。') from None
            raise ValueError('部署代理拒绝请求，请核对安装计划。') from None


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(15)
        if not self.server.slots.acquire(blocking=False):
            return
        try:
            pid, uid, gid = struct.unpack('3i', self.connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid not in self.server.allowed_uids:
                self.wfile.write(_encode({'ok': False, 'error': 'unavailable'}))
                return
            request = _read(self.rfile)
            if not isinstance(request, dict) or set(request) != {'method', 'values'} or not isinstance(request['method'], str):
                raise ValueError('Invalid envelope')
            if request['method'] in ('upgrade_authority_redeem','upgrade_authority_binding','upgrade_authority_revoke',
                                    'upgrade_authority_revoke_session'):
                result = self.server.agent.dispatch(request['method'], request['values'],peer_uid=uid)
            else:
                result = self.server.agent.dispatch(request['method'], request['values'])
            self.wfile.write(_encode({'ok': True, 'value': result}))
        except InstallConflict:
            self.wfile.write(_encode({'ok': False, 'error': 'conflict'}))
        except (ValueError, TypeError, KeyError, PermissionError):
            self.wfile.write(_encode({'ok': False, 'error': 'invalid'}))
        except Exception:
            try:
                self.wfile.write(_encode({'ok': False, 'error': 'unavailable'}))
            except OSError:
                pass
        finally:
            self.server.slots.release()


_UnixServer = getattr(socketserver, 'UnixStreamServer', socketserver.TCPServer)


class AgentServer(socketserver.ThreadingMixIn, _UnixServer):
    daemon_threads = True

    def __init__(self, path, agent, *, allowed_uids, socket_gid=None):
        if os.name != 'posix' or not hasattr(socket, 'SO_PEERCRED'):
            raise AgentUnavailable('受控部署代理当前要求Linux本机通信。')
        self.path = Path(path)
        if not self.path.is_absolute() or not allowed_uids or any(type(value) is not int or value < 0 for value in allowed_uids):
            raise ValueError('代理通信配置无效。')
        parent = _checked_directory(self.path.parent)
        if (parent.stat().st_mode & 0o022 or parent.stat().st_uid not in {0, os.getuid()}
                or self.path.exists() or self.path.is_symlink()):
            raise AgentUnavailable('代理socket目录不安全或入口已存在。')
        self.agent, self.allowed_uids, self.slots = agent, set(allowed_uids), threading.BoundedSemaphore(8)
        super().__init__(str(self.path), _Handler)
        self.path.chmod(0o660)
        if socket_gid is not None:
            os.chown(self.path, -1, socket_gid)
        self.identity = (self.path.stat().st_dev, self.path.stat().st_ino)

    def handle_error(self, request, client_address):
        # Do not print malformed requests, tracebacks or configuration secrets.
        pass

    def server_close(self):
        super().server_close()
        try:
            row = self.path.lstat()
            if (row.st_dev, row.st_ino) == self.identity:
                self.path.unlink()
        except FileNotFoundError:
            pass
