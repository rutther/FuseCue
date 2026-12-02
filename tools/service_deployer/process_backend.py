"""External-PG backend executing a verified release in owned child processes.

This backend does not create/manage a PostgreSQL cluster or act as a persistent
OS supervisor. Those deployment adapters are separate from the shared engine.
"""
import json
import hashlib
import os
import socket
import subprocess
import sys
import time
import uuid
import secrets
from urllib.error import URLError
from urllib.request import build_opener, HTTPRedirectHandler, Request
from .install_contract import uses_install_fence,step_document
from .execution_resources import intent,observed,process_identity
from .environment_snapshot import freeze_environment
from .storage import prepare_temporary_directory, _checked_directory, _mount_id


class BackendError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class ProcessServiceBackend:
    def __init__(self, *, runtime_environment, migration_environment, initialization, python=sys.executable,vault=None,storage=None):
        # Environments come from trusted deployment secrets/configuration, not a
        # browser-supplied process environment. No inherited website variables.
        self.runtime_environment = dict(runtime_environment)
        self.migration_environment = dict(migration_environment)
        self.initialization = dict(initialization)
        self.python = python
        self.process = None
        self.port = None
        self.execution,self.vault=None,vault
        self.storage, self.temporary_directory, self.temporary_identity = storage, None, None

    def bind_execution(self,context):
        self.execution=context

    def _environment(self, operation, release, migration=False):
        values = self.migration_environment if migration else self.runtime_environment
        environment = {key: value for key, value in os.environ.items() if key in ('PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP')}
        if any(not key.startswith('CONVERSATIONS_') or not isinstance(value, str) for key, value in values.items()):
            raise BackendError('部署环境字段无效。')
        environment.update(values)
        if 'temporary' in operation['plan'].get('storage', {}):
            if self.temporary_directory is None or self._temporary_identity() != self.temporary_identity:
                raise BackendError('原临时文件目录未准备或已被替换，未回退到系统临时盘。')
            environment.update(CONVERSATIONS_TEMP_ROOT=str(self.temporary_directory),
                TMPDIR=str(self.temporary_directory), TEMP=str(self.temporary_directory), TMP=str(self.temporary_directory))
        environment.update(PYTHONPATH=str(release.root), PYTHONDONTWRITEBYTECODE='1',
            DJANGO_SETTINGS_MODULE='service.settings', CONVERSATIONS_INSTANCE_ID=operation['plan']['instance_id'],
            CONVERSATIONS_RELEASE_DIGEST=release.digest)
        return environment

    def _temporary_identity(self):
        directory = _checked_directory(self.temporary_directory)
        stat = directory.stat()
        return stat.st_dev, stat.st_ino, stat.st_uid, stat.st_gid, stat.st_mode, _mount_id(directory)

    def _command(self, operation, release, arguments, *, input=None):
        fenced=uses_install_fence(release)
        if tuple(arguments)==('install_step',) and not fenced:
            raise BackendError('此发行物没有声明新的数据库执行能力，拒绝调用。')
        if tuple(arguments) in (('migrate','--noinput'),('initialize_service',)) and fenced:
            raise BackendError('此发行物要求带代次的数据库执行入口，拒绝裸管理命令。')
        args=[self.python,'-B',str(release.root/'manage.py'),*arguments]
        environment=self._environment(operation,release,migration=True)
        if self.execution is not None:
            record=intent(self.execution,'process','siteos-cv-process-'+uuid.uuid4().hex[:24],
                {'role':'management','command':list(arguments),'python':self.python})
            process=subprocess.Popen(args,cwd=release.root,env=environment,
                stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            try:
                observed(record,process_identity(process.pid))
                output,error=process.communicate(input=input,timeout=120)
                result=subprocess.CompletedProcess(args,process.returncode,output,error)
            except BaseException:
                if process.poll() is None:process.kill()
                process.communicate()
                raise
        else:result = subprocess.run(args,
                    cwd=release.root, env=self._environment(operation, release, migration=True),
                    input=input, capture_output=True, timeout=120)
        if result.returncode:
            # Arbitrary subprocess output can contain SQL or secrets.
            raise BackendError('服务部署步骤失败。')

    def provision(self, operation, release):
        if 'temporary' in operation['plan'].get('storage', {}):
            if self.storage is None or self.vault is None:
                raise BackendError('临时文件存储需要部署身份及目标存储清单。')
            label = 'process-storage:' + operation['plan']['instance_id']
            owner = self.vault.get_or_create(label, lambda: {'operation_id': operation['id'], 'owner_id': secrets.token_hex(32)})
            if owner['operation_id'] != operation['id']:
                raise BackendError('临时文件目录属于另一安装任务。')
            record = intent(self.execution, 'directory', 'directory-temporary', {
                'role': 'temporary', 'target': operation['plan']['storage']['temporary'],
                'relative': 'siteos-cv-temporary-' + hashlib.sha256(operation['plan']['instance_id'].encode()).hexdigest()[:24]})
            self.temporary_directory = prepare_temporary_directory(self.storage, operation, owner['owner_id'])
            self.temporary_identity = self._temporary_identity()
            if self.execution is not None:
                from .execution_resources import directory_identity
                observed(record, directory_identity(self.temporary_directory.parent))
        fenced=uses_install_fence(release)
        if fenced:step_document(operation,release,'bootstrap')
        if operation['plan'].get('database_mode') != 'external':
            raise BackendError('此适配器只接受已准备的独立PostgreSQL数据库。')
        if not self.runtime_environment.get('CONVERSATIONS_HEALTH_TOKEN'):
            raise BackendError('缺少运行健康检查凭据。')
        if self.vault is not None:
            for phase,migration in (('runtime',False),('migration',True)):
                values={key:value for key,value in self._environment(operation,release,migration=migration).items() if key.startswith('CONVERSATIONS_')}
                freeze_environment(self.vault,operation['id'],phase,values)
        self._command(operation, release, ['check', '--fail-level', 'ERROR'])
        self._command(operation, release, ['check_install_target'])
        if fenced:self._command(operation,release,['install_step'],input=step_document(operation,release,'bootstrap'))

    def migrate(self, operation, release):
        if uses_install_fence(release):self._command(operation,release,['install_step'],input=step_document(operation,release,'migrate'))
        else:self._command(operation, release, ['migrate', '--noinput'])

    def initialize(self, operation, release):
        if uses_install_fence(release):
            self._command(operation,release,['install_step'],input=step_document(operation,release,'initialize',self.initialization))
            return
        payload = {**self.initialization, 'operation_id': operation['id'],
                   'instance_id': operation['plan']['instance_id'], 'release_digest': release.digest}
        self._command(operation, release, ['initialize_service'], input=json.dumps(payload).encode())

    def start(self, operation, release):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            self.port = sock.getsockname()[1]
        record=intent(self.execution,'process','siteos-cv-process-'+uuid.uuid4().hex[:24],
            {'role':'service','command':['gunicorn'],'python':self.python})
        self.process = subprocess.Popen([self.python, '-B', '-m', 'gunicorn', 'service.wsgi:application',
                    '--bind', '127.0.0.1:' + str(self.port), '--workers', '1', '--timeout', '20',
                    '--access-logfile', '/dev/null', '--error-logfile', '/dev/null'],
                    cwd=release.root, env=self._environment(operation, release),
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if self.execution is not None:observed(record,process_identity(self.process.pid))

    def health(self, operation, release):
        opener = build_opener(NoRedirect())
        request = Request('http://127.0.0.1:' + str(self.port) + '/health/ready', headers={
                    'Authorization': 'Bearer ' + self.runtime_environment['CONVERSATIONS_HEALTH_TOKEN']})
        for _ in range(50):
            if self.process.poll() is not None:
                raise BackendError('服务启动失败。')
            try:
                with opener.open(request, timeout=2) as response:
                    body = response.read(4097)
                    if len(body) > 4096:
                        raise BackendError('健康响应异常。')
                    return json.loads(body)
            except (URLError, TimeoutError):
                time.sleep(0.1)
        raise BackendError('服务就绪检查超时。')

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
