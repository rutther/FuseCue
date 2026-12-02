"""Fixed installed process entry with a bounded, peer-authenticated startup wait."""
import argparse
from pathlib import Path
import sys
import time
from .agent_rpc import AgentClient, AgentUnavailable
from .launch import run_agent, run_web, web_configuration


def wait_for_agent(config, *, client=None, pause=time.sleep, attempts=90):
    client = client or AgentClient(config['agent_socket'], timeout=1)
    for index in range(attempts):
        try:
            row = client.call('catalog', {})
        except AgentUnavailable:
            if index + 1 == attempts:
                raise
            pause(1)
            continue
        if not isinstance(row, dict) or row.get('instance_id') != config['instance_id']:
            raise ValueError('安装页面与运行代理不属于同一实例。')
        return
    raise AgentUnavailable('部署代理启动等待已结束。')


def main(argv=None):
    parser = argparse.ArgumentParser(description='Installed conversations control process')
    parser.add_argument('role', choices=('agent', 'web'))
    parser.add_argument('--config', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.role == 'agent':
            run_agent(args.config)
        else:
            wait_for_agent(web_configuration(args.config))
            run_web(args.config)
    except Exception:
        print('Installed control process unavailable; inspect owned configuration and control service state.', file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
