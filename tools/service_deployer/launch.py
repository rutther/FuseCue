"""Independent deployment-agent and installer-web process entry points.

Linux agent config is private to the deployment identity. The web config holds
only its own login/signing files and the approved local agent socket path.
"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import socket
import stat
import sys
import threading
import time
from .agent import AgentLease, AgentBusy
from .agent_rpc import AgentClient, AgentServer
from .configuration import document, file_bytes, load_agent
from .scheduled_backup import ScheduledBackup


def _reclaim_socket(path):
    if not path.exists() and not path.is_symlink():
        return
    row = path.lstat()
    if not stat.S_ISSOCK(row.st_mode) or row.st_uid != os.getuid():
        raise AgentBusy('已有代理入口不是本部署身份的socket。')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(0.5)
        try:
            peer.connect(str(path))
        except ConnectionRefusedError:
            current = path.lstat()
            if (current.st_dev, current.st_ino) != (row.st_dev, row.st_ino):
                raise AgentBusy('代理socket在核对时发生变化。')
            path.unlink()
            return
        except FileNotFoundError:
            return
        raise AgentBusy('已有socket仍可连接，拒绝替换。')


def run_agent(config_path):
    config = load_agent(config_path)
    stop = threading.Event()
    schedule = ScheduledBackup(config.agent, Path(config_path).with_name('backup-schedule.json'))
    with AgentLease(config.agent.store.root):
        _reclaim_socket(config.socket_path)
        from .installed_application_origin import interrupt_installed_origins
        origin_interrupted=interrupt_installed_origins(config.agent.coordinator)
        upgrade_interrupted=config.agent.application_upgrades.interrupt_running() if config.agent.application_upgrades is not None else 0
        activation_interrupted=config.agent.restore_activations.interrupt_running()
        restore_resume_interrupted=config.agent.restore_resumes.interrupt_running()
        interrupted = config.agent.store.interrupt_running()
        recovery_interrupted=config.agent.recovery_requests.interrupt_running()
        backup_interrupted=config.agent.backup_requests.interrupt_running()
        backup_resume_interrupted=config.agent.backup_resumes.interrupt_running()
        restore_interrupted=config.agent.restore_requests.interrupt_running()
        server = AgentServer(config.socket_path, config.agent, allowed_uids=config.allowed_uids, socket_gid=config.socket_gid)
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.1), daemon=True)
        thread.start()
        def stopping(*_):
            stop.set()
        for name in ('SIGINT', 'SIGTERM'):
            signal.signal(getattr(signal, name), stopping)
        print(json.dumps({'agent': 'ready', 'instance_id': config.agent.storage.target_instance,
                            'interrupted_installation_origins':origin_interrupted,
                            'interrupted_application_upgrades':upgrade_interrupted,
                            'interrupted_operations': interrupted,'interrupted_recovery_requests':recovery_interrupted,
                            'interrupted_backup_requests': backup_interrupted,
                            'interrupted_backup_resume_requests': backup_resume_interrupted,
                            'interrupted_restore_requests': restore_interrupted,
                            'interrupted_restore_activation_requests': activation_interrupted,
                            'interrupted_restore_resume_requests': restore_resume_interrupted}), flush=True)
        try:
            next_schedule_check = 0.0
            while not stop.is_set():
                result = config.agent.run_next()
                if result is not None:
                    print(json.dumps({'operation_id': result.get('operation_id',result['id']),
                                      **({'recovery_request_id':result['id']} if result.get('kind') in ('review','confirm') else {}),
                                      'status': result['status']}), flush=True)
                else:
                    elapsed = time.monotonic()
                    if elapsed >= next_schedule_check:
                        next_schedule_check = elapsed + 30
                        report = schedule.check(datetime.now(timezone.utc))
                        if report is not None:
                            print(json.dumps(report), flush=True)
                    stop.wait(0.5)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)


def web_configuration(path):
    value = document(path)
    required = {'schema_version', 'instance_id', 'state_root', 'agent_socket', 'bootstrap_token_file',
                'signing_key_file', 'bind_host', 'bind_port', 'allowed_hosts', 'local_http'}
    if (set(value) != required or value['bind_host'] not in ('127.0.0.1', '::1')
            or type(value['bind_port']) is not int or not 1 <= value['bind_port'] <= 65535
            or type(value['local_http']) is not bool or not isinstance(value['allowed_hosts'], list)
            or not value['allowed_hosts'] or any(not isinstance(host, str) or '*' in host or len(host) > 253 for host in value['allowed_hosts'])
            or (value['local_http'] and any(host not in ('127.0.0.1', 'localhost', '::1') for host in value['allowed_hosts']))):
        raise ValueError('安装页面监听、域名或HTTPS配置无效。')
    for key in ('state_root', 'agent_socket', 'bootstrap_token_file', 'signing_key_file'):
        if not Path(value[key]).is_absolute():
            raise ValueError('安装页面配置路径必须是绝对路径。')
    return value


def web_application(config_path=None):
    config = web_configuration(config_path or os.environ.get('CONVERSATIONS_INSTALLER_CONFIG', ''))
    signing_key = file_bytes(config['signing_key_file'], private=True, limit=512).decode().strip()
    access_token = file_bytes(config['bootstrap_token_file'], private=True, limit=512).decode().strip()
    if len(signing_key) < 24 or len(access_token) < 40:
        raise ValueError('安装页面独立凭据长度不足。')
    os.environ.update(DJANGO_SETTINGS_MODULE='tools.service_deployer.web_settings',
                      CONVERSATIONS_INSTALLER_INSTANCE_ID=config['instance_id'],
                      CONVERSATIONS_INSTALLER_SECRET_KEY=signing_key)
    import django
    django.setup()
    from django.conf import settings
    settings.ALLOWED_HOSTS = config['allowed_hosts']
    settings.CSRF_COOKIE_SECURE = not config['local_http']
    settings.INSTALLER_COOKIE_SECURE = not config['local_http']
    from .web import InstallerRuntime, bind_runtime
    runtime = InstallerRuntime(Path(config['state_root']), config['instance_id'], {})
    runtime.access.configure(access_token)
    runtime.connect_agent(AgentClient(config['agent_socket']))
    bind_runtime(runtime)
    from django.core.wsgi import get_wsgi_application
    return get_wsgi_application()


def run_web(config_path):
    config = web_configuration(config_path)
    from gunicorn.app.base import BaseApplication
    class InstallerApplication(BaseApplication):
        def load_config(self):
            host = '[' + config['bind_host'] + ']' if ':' in config['bind_host'] else config['bind_host']
            for key, value in {'bind': host + ':' + str(config['bind_port']), 'workers': 1, 'threads': 4,
                    'timeout': 30, 'accesslog': None, 'errorlog': '-', 'capture_output': False}.items():
                self.cfg.set(key, value)
        def load(self):
            return web_application(config_path)
    InstallerApplication().run()


def main():
    parser = argparse.ArgumentParser(description='Run the independent installer web or restricted deployment agent.')
    parser.add_argument('role', choices=('agent', 'web', 'access'))
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--action', choices=('issue', 'revoke'))
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if args.role == 'access' and (not args.action or (args.action == 'issue') != bool(args.output)):
        parser.error('access issue requires --output; access revoke accepts no --output')
    if args.role != 'access' and (args.action or args.output):
        parser.error('access options cannot change agent or web startup')
    try:
        if args.role == 'access':
            from .maintenance_access import issue_from_config, revoke_from_config
            result = issue_from_config(args.config, args.output) if args.action == 'issue' else revoke_from_config(args.config)
            print(json.dumps(result), flush=True)
        else:
            (run_agent if args.role == 'agent' else run_web)(args.config)
    except Exception:
        print('Deployment control startup failed; verify private configuration, signed catalog and service state.', file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
