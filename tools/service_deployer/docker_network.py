"""Owned per-instance bridge for reachable services; never adopt shared networks."""
import hashlib
import ipaddress
import json
import re
import subprocess
import uuid
from .docker_control import DockerControl


class DockerNetworkError(RuntimeError):
    pass


class DockerNetwork(DockerControl):
    error_type = DockerNetworkError

    def __init__(self, *, instance_id, owner_id, runner=subprocess.run):
        if (not isinstance(instance_id,str) or not re.fullmatch('[A-Za-z0-9._-]{1,100}',instance_id)
                or not isinstance(owner_id,str) or not re.fullmatch('[a-f0-9]{64}',owner_id)):
            raise DockerNetworkError('服务网络实例或归属无效。')
        self.instance_id, self.runner = instance_id, runner
        self.instance_hash = hashlib.sha256(instance_id.encode()).hexdigest()[:24]
        self.name = 'siteos-conversations-'+self.instance_hash
        self.labels = {'siteos.conversations.instance':instance_id,'siteos.conversations.owner':owner_id}
        self.options = {'com.docker.network.bridge.host_binding_ipv4':'127.0.0.1',
                        'com.docker.network.bridge.gateway_mode_ipv4':'nat',
                        'com.docker.network.bridge.enable_ip_masquerade':'true',
                        'com.docker.network.bridge.enable_icc':'true'}

    def _engine(self):
        row = self._run(['version','--format','{{json .Server.Version}}'])
        try:
            version = json.loads(row.stdout)
            match = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)(?:\+[A-Za-z0-9._-]+)?',version) if isinstance(version,str) else None
            if not match or tuple(map(int,match.groups())) < (28,0,0):
                raise ValueError('Unsupported engine')
        except (ValueError,TypeError):
            raise DockerNetworkError('此loopback端口拓扑要求已核验的稳定Docker28或以上版本；旧目标须使用经验证的独立入口防护。') from None

    def _network(self):
        result = self._run(['network','inspect',self.name],check=False)
        if result.returncode:
            error = result.stderr.lower()
            if b'network' in error and (b'not found' in error or b'no such network' in error):
                return None
            raise DockerNetworkError('无法核验服务网络，未将控制失败当作网络不存在。')
        try:
            if len(result.stdout)>1024**2:
                raise ValueError('Oversized network')
            rows=json.loads(result.stdout)
            if not isinstance(rows,list) or len(rows)!=1 or not isinstance(rows[0],dict):
                raise ValueError('Bad network')
            return rows[0]
        except (ValueError,TypeError):
            raise DockerNetworkError('服务网络响应无效。') from None

    def _owned(self,row):
        if (row.get('Name')!=self.name or not re.fullmatch('[a-f0-9]{64}',row.get('Id',''))
                or row.get('Driver')!='bridge' or row.get('Scope')!='local'
                or any(row.get(key) is not False for key in ('Internal','Ingress','EnableIPv6','Attachable'))
                or row.get('Options')!=self.options
                or any(row.get('Labels',{}).get(key)!=value for key,value in self.labels.items())):
            raise DockerNetworkError('网络身份或隔离策略不属于本实例，未接管。')
        ipam=row.get('IPAM',{})
        try:
            configs=ipam['Config']
            if ipam['Driver']!='default' or ipam.get('Options') not in (None,{}) or len(configs)!=1:
                raise ValueError('IPAM changed')
            network=ipaddress.IPv4Network(configs[0]['Subnet'])
            gateway=ipaddress.IPv4Address(configs[0]['Gateway'])
            if not network.is_private or gateway not in network:
                raise ValueError('Non-private network')
        except (ValueError,TypeError,KeyError):
            raise DockerNetworkError('网络地址分配不符合批准的私有IPv4拓扑。') from None
        members=row.get('Containers')
        if not isinstance(members,dict) or len(members)>64:
            raise DockerNetworkError('服务网络成员无效或超出范围。')
        allowed={'siteos-cv-app-'+self.instance_hash,'siteos-cv-pg-'+self.instance_hash}
        for identifier,member in members.items():
            if not re.fullmatch('[a-f0-9]{64}',identifier) or not isinstance(member,dict):
                raise DockerNetworkError('服务网络成员标识无效。')
            name=member.get('Name','')
            if not isinstance(name,str):
                raise DockerNetworkError('服务网络成员名称无效。')
            generated=bool(re.fullmatch('siteos-cv-app-'+self.instance_hash+'-g[a-f0-9]{20}',name))
            backup=bool(re.fullmatch('siteos-cv-backup-[a-f0-9]{24}',name))
            media=bool(re.fullmatch('siteos-cv-media-[a-f0-9]{24}',name))
            if name not in allowed and not generated and not backup and not media and not re.fullmatch('siteos-cv-job-[a-f0-9]{24}',name):
                raise DockerNetworkError('网络包含其他应用，拒绝操作。')
            container=self._inspect(identifier) or {}
            if generated:
                generation=container.get('Config',{}).get('Labels',{}).get('siteos.conversations.application_generation')
                try:
                    if (not isinstance(generation,str) or str(uuid.UUID(generation))!=generation
                            or name!='siteos-cv-app-'+self.instance_hash+'-g'+hashlib.sha256(generation.encode()).hexdigest()[:20]):
                        raise ValueError('Generation mismatch')
                except (ValueError,TypeError,AttributeError):
                    raise DockerNetworkError('应用代次与网络成员名称不符，未接管。') from None
            if backup:
                labels=container.get('Config',{}).get('Labels',{})
                request=labels.get('siteos.conversations.backup-request')
                contract=labels.get('siteos.conversations.backup-contract')
                try:
                    if (not isinstance(request,str) or str(uuid.UUID(request))!=request
                            or name!='siteos-cv-backup-'+uuid.UUID(request).hex[:24]
                            or not isinstance(contract,str) or not re.fullmatch('[a-f0-9]{64}',contract)):
                        raise ValueError('Backup contract mismatch')
                except (ValueError,TypeError,AttributeError):
                    raise DockerNetworkError('备份请求与原网络成员合同不符，未接管。') from None
            if media:
                labels=container.get('Config',{}).get('Labels',{})
                request=labels.get('siteos.conversations.media-operation')
                action=labels.get('siteos.conversations.media-action');attempt=labels.get('siteos.conversations.media-attempt')
                try:
                    if (not isinstance(request,str) or str(uuid.UUID(request))!=request
                            or action not in ('begin','apply','finish') or not isinstance(attempt,str)
                            or not attempt.isascii() or not attempt.isdecimal() or str(int(attempt))!=attempt
                            or not 1<=int(attempt)<=64
                            or name!='siteos-cv-media-'+hashlib.sha256(json.dumps([request,action,int(attempt)],
                                sort_keys=True,separators=(',',':')).encode()).hexdigest()[:24]
                            or any(not isinstance(labels.get(key),str) or re.fullmatch('[a-f0-9]{64}',labels[key]) is None
                                for key in ('siteos.conversations.media-request','siteos.conversations.media-helper'))):
                        raise ValueError('Media job contract mismatch')
                except (ValueError,TypeError,AttributeError):
                    raise DockerNetworkError('附件恢复任务与原网络成员合同不符，未接管。') from None
            if (container.get('Id')!=identifier or container.get('Name')!='/'+name
                    or any(container.get('Config',{}).get('Labels',{}).get(key)!=value for key,value in self.labels.items())
                    or container.get('NetworkSettings',{}).get('Networks',{}).get(self.name,{}).get('NetworkID')!=row['Id']):
                raise DockerNetworkError('网络成员不属于此部署，未断开或接管。')
        return row

    def ensure(self):
        self._engine()
        row=self._network()
        if row is None:
            args=['network','create','--driver','bridge']
            for key,value in sorted(self.labels.items()):
                args += ['--label',key+'='+value]
            for key,value in sorted(self.options.items()):
                args += ['--opt',key+'='+value]
            created=self._run([*args,self.name]).stdout.decode().strip()
            if not re.fullmatch('[a-f0-9]{64}',created):
                raise DockerNetworkError('服务网络没有返回可核对的实际ID。')
            row=self._network()
            if row is None or row.get('Id')!=created:
                raise DockerNetworkError('新建服务网络身份不匹配。')
        row=self._owned(row)
        return {'name':self.name,'id':row['Id'],'driver':'bridge'}

    def remove_if_empty(self):
        row=self._network()
        if row is None:
            return
        self._owned(row)
        if row['Containers']:
            raise DockerNetworkError('网络仍有运行资源，不自动断开。')
        self._run(['network','rm',row['Id']])

    def validate(self, identifier):
        self._engine()
        row=self._network()
        if row is None or row.get('Id')!=identifier:
            raise DockerNetworkError('已固定服务网络不存在或已更换，不自动创建替代网络。')
        return self._owned(row)
