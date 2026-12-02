"""Shared bounded Docker transport; policy remains with each owned resource."""
import json
import os
import subprocess


class DockerControlTimeout(RuntimeError):
    """A bounded local control command expired, distinct from daemon errors."""


class DockerControl:
    error_type = RuntimeError
    timeout_type = DockerControlTimeout

    def _run(self, args, *, check=True, timeout=30, input=None):
        mutations={'create','start','stop','restart','rm','run','pause','unpause','kill','cp','update',
            'rename','commit','build','load','import','pull'}
        if args and (args[0] in mutations or len(args)>1 and args[0] in ('network','volume','image')
                and args[1] in mutations|{'connect','disconnect','prune','tag','push'}):
            from .storage_reattachment_state import require_normal_storage_execution
            require_normal_storage_execution()
        try:
            environment = {key:value for key,value in os.environ.items()
                           if key not in {'DOCKER_HOST','DOCKER_CONTEXT','DOCKER_TLS_VERIFY','DOCKER_CERT_PATH'}}
            runner=getattr(self,'runner',subprocess.run)
            result = runner(['docker', '--host', 'unix:///var/run/docker.sock', *args],
                                 capture_output=True, timeout=timeout, input=input, env=environment)
        except subprocess.TimeoutExpired:
            raise self.timeout_type('容器控制命令超过等待时限。') from None
        except OSError:
            raise self.error_type('容器控制不可用。') from None
        if check and result.returncode:
            raise self.error_type('容器操作失败。')
        return result

    def _inspect(self, name=None):
        result = self._run(['inspect', name or self.name], check=False)
        if result.returncode:
            if b'no such object' in result.stderr.lower() or b'no such container' in result.stderr.lower():
                return None
            raise self.error_type('无法核对容器状态。')
        try:
            if len(result.stdout) > 1024 * 1024:
                raise ValueError('Oversized report')
            rows = json.loads(result.stdout)
            if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
                raise ValueError('Bad report')
            return rows[0]
        except (ValueError, TypeError):
            raise self.error_type('容器状态无效。') from None
