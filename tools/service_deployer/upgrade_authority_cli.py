"""Root-only maintenance tickets. Never available through HTTP or agent RPC.

The credential goes to a new private file, never stdout. Configuration loading
does not execute an upgrade; current-head and approved-release checks constrain
issuance and workers independently revalidate before their next side effect.
"""
import argparse
import json
import os
from pathlib import Path
import sys

from .configuration import load_agent
from .control_files import checked_file, file_bytes
from .upgrade_authority import _root, _scope


def _authority(config_path):
    _root()
    checked_file(config_path, private=True, limit=65536)
    queue = load_agent(config_path).agent.application_upgrades
    if queue is None or getattr(queue, 'authority', None) is None:
        raise ValueError('此部署尚未配置Root升级授权。')
    return queue


def _scope_file(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('维护范围含重复字段。')
            result[key] = value
        return result
    return _scope(json.loads(file_bytes(path, private=True, limit=8192), object_pairs_hook=unique))


def _validate_scope(queue, scope):
    head = queue.authority.versions.head(scope['deployment_id'])
    if (head is None or head['fingerprint'] != scope['head_fingerprint']
            or head['version']['release_digest'] != scope['source_release']):
        raise ValueError('维护范围不对应当前已认证的部署指针。')
    queue.catalog._pair(scope['source_release'])
    queue.catalog._pair(scope['target_release'])
    for action in ('upgrade', 'rollback'):
        if action in scope['actions']:
            queue.catalog.approve(scope['source_release'], head['version']['image_id'],
                                  scope['target_release'], mode=action)
    if scope['original_id'] is not None:
        with queue.authority.store._write() as db:
            original = queue._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',
                                                        [scope['original_id']]).fetchone())
            if (original['deployment_id'] != scope['deployment_id']
                    or original['target_release'] != scope['target_release']):
                raise ValueError('维护范围与原升级身份或目标不符。')


def issue_from_config(config_path, scope_path, output_path, *, duration=1800):
    config_path, output_path = Path(config_path), Path(output_path)
    queue = _authority(config_path)
    if (not output_path.is_absolute() or output_path.parent != config_path.parent
            or output_path.name in ('.', '..')):
        raise ValueError('维护凭据必须写入Root配置私有目录中的新文件。')
    scope = _scope_file(scope_path)
    _validate_scope(queue, scope)
    descriptor = os.open(output_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                         | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    created = os.fstat(descriptor)
    grant = None
    try:
        with os.fdopen(descriptor, 'w', encoding='ascii') as stream:
            grant = queue.authority.issue(scope, duration=duration)
            stream.write(grant['token'] + '\n')
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        # Revoke even when persistence failed after Root issued the ticket.
        # Do not remove a replacement or an existing credential file.
        try:
            if grant is not None:
                queue.authority.revoke(grant['id'])
        finally:
            try:
                current = output_path.lstat()
                if (current.st_dev, current.st_ino) == (created.st_dev, created.st_ino):
                    output_path.unlink()
            except FileNotFoundError:
                pass
        raise
    return {key: grant[key] for key in ('id', 'expires_at', 'scope_hash')} | {'credential_file':str(output_path)}


def revoke_from_config(config_path, grant_id):
    queue = _authority(Path(config_path))
    queue.authority.revoke(grant_id)
    return {'id':grant_id, 'state':'revoked'}


def main(argv=None):
    parser = argparse.ArgumentParser(description='Root本机签发或撤销限定范围的升级维护凭据。')
    parser.add_argument('--agent-config', required=True)
    commands = parser.add_subparsers(dest='command', required=True)
    issue = commands.add_parser('issue')
    issue.add_argument('--scope-file', required=True)
    issue.add_argument('--output', required=True)
    issue.add_argument('--duration', type=int, default=1800)
    revoke = commands.add_parser('revoke')
    revoke.add_argument('--grant-id', required=True)
    args = parser.parse_args(argv)
    try:
        result = (issue_from_config(args.agent_config, args.scope_file, args.output, duration=args.duration)
                  if args.command == 'issue' else revoke_from_config(args.agent_config, args.grant_id))
    except (OSError, ValueError, PermissionError, RuntimeError):
        # No exception repr: paths/configuration or adapter errors may be sensitive.
        print('维护授权未完成；核对本机Root身份、私有配置、当前版本与授权范围。', file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
