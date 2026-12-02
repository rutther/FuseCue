"""Fixed managed Web lifecycle; durable authorization/intent live in the caller.

Never calls the legacy idempotent start(): finding any existing container is an
inspection case. A created container must be persisted before it can be started.
No workers, channel switches, migrations or caller-selected commands are run.
"""
import re

from .recovery_resources import _container_state, _environment, _isolated


WEB_COMMAND = ('-B','-m','gunicorn','service.wsgi:application','--bind','0.0.0.0:8000',
    '--workers','1','--timeout','30','--access-logfile','/dev/null','--error-logfile','/dev/null')


class LocalApplication:
    def __init__(self, service):
        self.service = service

    def _requirements(self):
        service=self.service
        if (not service.image_contract or service.network_id is None or service.loopback_port is None
                or service.media_root is None or service.temporary_root is None):
            raise ValueError('受管应用要求签名镜像、专用网络、批准端口与私有存储。')

    def inspect(self, environment, *, allow_created=False):
        self._requirements()
        service=self.service
        row=service._inspect()
        if row is None:return None
        service._owned(row,allow_created=allow_created)
        state=_container_state(row)
        if state['status'] not in ('running','exited','created'):
            raise ValueError('本地应用容器不处于可核对的稳定状态。')
        if state['status']=='created' and (not allow_created or row['State'].get('StartedAt')!='0001-01-01T00:00:00Z'
                or type(row.get('RestartCount')) is not int or row['RestartCount']!=0):
            raise ValueError('本地应用不是从未启动的原创建容器。')
        _isolated(row,'10001:10001')
        _environment(row,environment)
        config,host=row.get('Config',{}),row.get('HostConfig',{})
        if (config.get('Entrypoint')!=[service.python] or config.get('Cmd')!=list(WEB_COMMAND)
                or host.get('AutoRemove') is not False
                or host.get('RestartPolicy')!={'Name':'unless-stopped','MaximumRetryCount':0}):
            raise ValueError('本地应用执行命令或持久运行策略与批准合同不同。')
        return row

    def observe_stop(self, environment, identity):
        """Read exact stopped state without replaying a stop or writing receipts.

        Both the original worker and an independently authorized recovery can
        use these facts. A stopped container need not have exited cleanly;
        this proves quiescence of this process only, not database or worker
        quiescence, intent ownership, or permission to continue an upgrade.
        """
        if not isinstance(identity, str) or not re.fullmatch('[a-f0-9]{64}', identity):
            raise ValueError('停止核对需要精确容器CID。')
        stopped = self.inspect(environment)
        if (stopped is None or stopped.get('Id') != identity
                or stopped['State']['Status'] != 'exited'
                or stopped['State']['Running'] is not False
                or type(stopped['State'].get('Pid')) is not int
                or stopped['State']['Pid'] != 0):
            raise ValueError('原应用停止结果未知，未重试、删除或重新启动。')
        return {'container_id': identity, 'stopped': True}

    def stop_existing(self,environment,identity,*,check_current,before_stop):
        """One explicit stop of a proven old generation, preserving its CID.

        The coordinator journals its stop intent before this mutation and
        reconciles any lost response; this method never retries or restarts.
        """
        self._requirements()
        if (not isinstance(identity,str) or not re.fullmatch('[a-f0-9]{64}',identity)
                or not callable(check_current) or not callable(before_stop)):
            raise ValueError('停止原应用必须绑定精确CID和当前持久版本切换授权。')
        check_current()
        original=self.inspect(environment)
        if original is None or original.get('Id')!=identity or original['State']['Running'] is not True:
            raise ValueError('原应用不在已证明的运行状态，未停止其他容器。')
        before_stop(identity)
        check_current()
        current=self.inspect(environment)
        if current is None or current.get('Id')!=identity or current['State']['Running'] is not True:
            raise ValueError('原应用在停止前已变化，保留现场供核对。')
        check_current()
        self.service._run(['stop','--time','20',identity],timeout=45)
        stopped=self.observe_stop(environment, identity)
        check_current()
        return stopped

    def start_new(self, environment, *, check_current, on_created):
        """Exactly one fresh create/start attempt. Unknown outcomes are preserved."""
        self._requirements()
        if not callable(check_current) or not callable(on_created):
            raise ValueError('本地应用启动必须绑定当前执行授权与持久容器记录。')
        service=self.service
        check_current()
        service.release.revalidate()
        args=service._base(service.name,environment)
        if service._inspect() is not None:
            raise ValueError('本地应用容器已存在，先核对原任务，不会自动启动或重新创建。')
        args[0]='create'
        args+=['--publish','127.0.0.1:'+str(service.loopback_port)+':8000/tcp',
            '--restart','unless-stopped','--entrypoint',service.python,service.image,*WEB_COMMAND]
        check_current()
        created=service._run(args)
        if (not isinstance(created.stdout,bytes) or len(created.stdout)>128
                or not re.fullmatch(b'[a-f0-9]{64}',created.stdout.strip())):
            raise ValueError('本地应用创建结果未知，保留原现场待核对。')
        identity=created.stdout.strip().decode('ascii')
        row=self.inspect(environment,allow_created=True)
        if row is None or row.get('Id')!=identity or row['State']['Status']!='created':
            raise ValueError('本地应用创建身份或未启动状态无法核对。')
        on_created(identity)
        return self._start_created(environment,identity,check_current=check_current)

    def start_existing(self,environment,identity,*,check_current,before_start):
        """Continue only the persisted, never-started application CID.

        The caller owns the new durable write authorization and must reconcile
        the complete deployment before this fixed startup primitive is invoked.
        """
        self._requirements()
        if (not isinstance(identity,str) or re.fullmatch('[a-f0-9]{64}',identity) is None
                or not callable(check_current) or not callable(before_start)):
            raise ValueError('原应用续行需要精确CID和当前写入授权。')
        check_current();self.service.release.revalidate()
        row=self.inspect(environment,allow_created=True)
        if row is None or row['Id']!=identity or row['State']['Status']!='created':
            raise ValueError('原应用不是同一个从未启动的创建结果，未重启。')
        before_start(identity)
        return self._start_created(environment,identity,check_current=check_current)

    def _start_created(self,environment,identity,*,check_current):
        """Shared final contract/authority gate for fresh and continued CIDs."""
        service=self.service
        check_current()
        service._validate_network()
        service._validate_image()
        row=self.inspect(environment,allow_created=True)
        if row is None or row.get('Id')!=identity or row['State']['Status']!='created':
            raise ValueError('原本地应用在启动前已经变化，未启动。')
        check_current()
        service._run(['start',identity])
        row=self.inspect(environment)
        if row is None or row.get('Id')!=identity or not row['State']['Running']:
            raise ValueError('原本地应用未保持运行，保留现场待核对。')
        check_current()
        health=service.health(container_id=identity)
        row=self.inspect(environment)
        if row is None or row.get('Id')!=identity or not row['State']['Running']:
            raise ValueError('健康检查后原本地应用身份或状态已变化。')
        check_current()
        return {'container_id':identity,'health':health,'loopback_port':service.loopback_port}
