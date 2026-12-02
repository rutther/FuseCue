"""Owned systemd units for the standalone installer, not a command RPC surface."""
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import time
import urllib.error
import urllib.request
from .control_environment import _trusted_parent
from .control_identity import account_name, ensure_identity
from .control_profile import _read, _file, _directory, _json
from .release import verify_release


def unit_argument(value, *, command=False):
    value = str(value)
    if not value or any(c in value for c in '\r\n\0'):
        raise ValueError('服务参数包含不支持的控制字符。')
    value = value.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%')
    # Only ExecStart's command parser expands environment variables; path
    # directives keep a literal dollar. Both parse systemd specifiers.
    if command:
        value = value.replace('$', '$$')
    return '"' + value + '"'


def _identity(profile):
    short = hashlib.sha256(profile['instance_id'].encode()).hexdigest()[:12]
    root = Path(profile['root'])
    if (not root.is_absolute() or profile['runtime_directory'] != 'siteos-cv-' + short
            or profile['web_user'] != account_name(profile['instance_id'])
            or any(type(profile[key]) is not int or not 20000 <= profile[key] <= 29999 for key in ('web_uid', 'web_gid'))
            or type(profile['port']) is not int or not 1024 <= profile['port'] <= 65535
            or not re.fullmatch('[a-f0-9]{64}', profile['owner_id'])
            or any(profile[key] != str(root / relative) for key, relative in
                   [('agent_config', 'private/agent.json'), ('web_config', 'web/web.json'),
                    ('python', 'venv/bin/python'), ('entry', 'entry.py')])):
        raise ValueError('服务托管档案身份或固定路径不匹配。')
    return 'siteos-cv-' + short


def _working_directory(value):
    # WorkingDirectory is a single path, unlike ExecStart/ReadWritePaths lists:
    # its parser treats wrapping quotes as literal path characters.
    value = str(value)
    unit_argument(value)  # shared control-character rejection
    if value != value.strip():
        raise ValueError('系统服务工作目录不能以空白开头或结尾。')
    return value.replace('%', '%%')


def validate_profile(profile):
    _identity(profile)
    root = Path(profile['root'])
    _trusted_parent(root)
    record = json.loads(_read(root / 'profile.json'))
    if (record['instance_id'] != profile['instance_id'] or record['owner_id'] != profile['owner_id']
            or record['root'] != str(root) or record['port'] != profile['port']):
        raise ValueError('服务托管档案与持久归属记录不一致。')
    identity = ensure_identity(root / 'private/identity.json', instance_id=record['instance_id'],
        owner_id=record['owner_id'], forbidden_ids={0, 10001, record['postgres']['uid'], record['postgres']['gid']})
    if identity['uid'] != profile['web_uid'] or identity['gid'] != profile['web_gid']:
        raise ValueError('服务托管OS身份不匹配。')
    web_owner = {'uid': identity['uid'], 'gid': identity['gid']}
    files = [('agent', root / 'private/agent.json', {}), ('vault', root / 'private/vault.key', {}),
             ('web', root / 'web/web.json', web_owner), ('bootstrap', root / 'web/bootstrap.key', web_owner),
             ('signing', root / 'web/signing.key', web_owner)]
    seal = {name: hashlib.sha256(_read(path, **owner)).hexdigest() for name, path, owner in files}
    if _read(root / 'private/seal.json') != _json(seal):
        raise ValueError('安装控制配置或密钥发生变化，拒绝启动。')
    release = root / 'release'
    verify_release(release / 'source', _read(release / 'release.json', mode=0o444, limit=256*1024),
                   _read(release / 'release.sig', mode=0o444), _read(release / 'publisher.pub', mode=0o444))
    roots=dict(record['roots'])
    agent=json.loads(_read(root/'private/agent.json'))
    if agent.get('capacity')!=record.get('capacity'):
        raise ValueError('共享容量策略与原安装档案不一致。')
    if record.get('capacity') is not None:
        from .capacity import validate_capacity_policy
        from .storage import _checked_directory
        policy=record['capacity'];validate_capacity_policy(policy,agent['database_targets'])
        capacity_root=_checked_directory(Path(policy['root']))
        state=capacity_root.stat()
        if os.name=='posix' and (state.st_uid!=0 or stat.S_IMODE(state.st_mode)!=0o700):
            raise ValueError('共享容量账本归属或权限已变化。')
        roots['_deployment_capacity']=str(capacity_root)
    return roots


def render_units(profile, *, roots):
    prefix = _identity(profile)
    root = Path(profile['root'])
    base = ('[Unit]\nDescription=SiteOS conversations installer ' + prefix + '\n'
            'After=network.target docker.service\nStartLimitIntervalSec=120\nStartLimitBurst=5\n')
    common = ('\n[Service]\nType=simple\nRestart=on-failure\nRestartSec=3\nTimeoutStopSec=45\n'
              'UMask=0077\nEnvironment=PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1\n'
              'WorkingDirectory=' + _working_directory(root) + '\nNoNewPrivileges=yes\n'
              'ProtectSystem=strict\nProtectHome=yes\nPrivateTmp=yes\n'
              'RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6\n'
              'StandardOutput=journal\nStandardError=journal\n')
    command = unit_argument(profile['python'], command=True) + ' -I -B ' + unit_argument(profile['entry'], command=True)
    agent = (base + common + 'User=root\nGroup=' + profile['web_user'] + '\n'
        'ExecStart=' + command + ' agent --config ' + unit_argument(profile['agent_config'], command=True) + '\n'
        'RuntimeDirectory=' + profile['runtime_directory'] + '\nRuntimeDirectoryMode=0750\n'
        'RuntimeDirectoryPreserve=yes\nReadWritePaths=' + unit_argument(root) + ' '
        + unit_argument('/run/' + profile['runtime_directory']) + '\n'
        + ''.join('ReadWritePaths=' + unit_argument(value) + '\n' for value in sorted(set(roots.values())))
        + '\n[Install]\nWantedBy=multi-user.target\n')
    web = (base.replace('\nStartLimitIntervalSec', '\nRequires='+prefix+'-agent.service\nAfter='+prefix+'-agent.service'
                        + '\nPartOf='+prefix+'-agent.service\nStartLimitIntervalSec') + common
        + 'User=' + profile['web_user'] + '\nGroup=' + profile['web_user'] + '\nSupplementaryGroups=\n'
        + 'ExecStart=' + command + ' web --config ' + unit_argument(profile['web_config'], command=True) + '\n'
        + 'CapabilityBoundingSet=\nAmbientCapabilities=\nPrivateDevices=yes\n'
        + 'ReadWritePaths=' + unit_argument(root / 'web') + '\n'
        + 'InaccessiblePaths=' + unit_argument(root / 'private')
        + ' -/var/run/docker.sock -/run/docker.sock -/run/containerd\n'
        + '\n[Install]\nWantedBy=multi-user.target\n')
    return {prefix+'-agent.service': agent, prefix+'-web.service': web}


def _run(args, runner, timeout=30):
    try:
        row = runner(args, capture_output=True, timeout=timeout,
                     env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LANG': 'C'})
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError('安装控制系统服务命令不可用或超时。') from None
    if row.returncode:
        raise ValueError('安装控制系统服务未通过检查，保留当前状态。')


def assert_port_available(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as peer:
        try:
            peer.bind(('127.0.0.1', port))
        except OSError:
            raise ValueError('安装面板端口已占用，未停止其他服务。') from None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def wait_for_http(profile, *, attempts=90, pause=time.sleep):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    expected = {'schema_version': 1, 'id': 'siteos.conversations-installer',
                'instance_id': profile['instance_id'], 'status': 'ready'}
    for index in range(attempts):
        try:
            with opener.open('http://127.0.0.1:'+str(profile['port'])+'/control/ready/', timeout=2) as response:
                body = response.read(4097)
                if response.status != 200 or len(body) > 4096 or json.loads(body) != expected:
                    raise ValueError('安装面板HTTP身份或就绪响应不匹配。')
                return
        except (OSError, urllib.error.URLError):
            if index + 1 == attempts:
                raise ValueError('安装面板未达到真实HTTP就绪，不能标记启动成功。') from None
            pause(1)


def activate(profile, *, unit_root=Path('/etc/systemd/system'), runner=subprocess.run):
    roots = validate_profile(profile)
    units = render_units(profile, roots=roots)
    unit_root = Path(unit_root)
    _trusted_parent(unit_root)
    owned_root = Path(profile['root']) / 'units'
    # Inspect all global names before any file or systemd mutation.
    for name, body in units.items():
        target, source = unit_root / name, owned_root / name
        if target.exists() or target.is_symlink():
            if not target.is_symlink() or os.readlink(target) != str(source):
                raise ValueError('已有同名系统服务来源不明，未覆盖或重启。')
            _read(source, mode=0o444)
            if source.read_bytes() != body.encode():
                raise ValueError('已有系统服务定义发生变化。')
    ready = Path(profile['root']) / 'private/supervisor.json'
    recorded = None
    if ready.exists() or ready.is_symlink():
        recorded = json.loads(_read(ready))
        if recorded != {'owner_id': profile['owner_id'], 'units': units}:
            raise ValueError('系统服务托管归属记录不匹配。')
    if recorded is None:
        assert_port_available(profile['port'])
    _directory(owned_root)
    for name, body in units.items():
        _file(owned_root / name, body.encode(), mode=0o444)
    _file(ready, _json({'owner_id': profile['owner_id'], 'units': units}))
    # Validate syntax before publishing any unit link.
    _run(['/usr/bin/systemd-analyze', 'verify', *(str(owned_root/name) for name in units)], runner)
    for name in units:
        target = unit_root / name
        if not target.is_symlink():
            target.symlink_to(owned_root / name)
    _run(['/usr/bin/systemctl', 'daemon-reload'], runner)
    _run(['/usr/bin/systemctl', 'enable', '--now', *units], runner, timeout=120)
    _run(['/usr/bin/systemctl', 'is-active', '--quiet', *units], runner)
    wait_for_http(profile)
    return {'status': 'installer_ready', 'instance_id': profile['instance_id'], 'units': list(units),
            'url': 'http://127.0.0.1:'+str(profile['port'])+'/', 'business_database_created': False}
