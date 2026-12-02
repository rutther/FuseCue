"""Bounded, two-observation Docker inventory, including retained containers.

Discovery is NOT ownership verification, adoption, or permission to execute.
Callers must authenticate every relevant resource against its original exact
CID/intent and release-specific contract. Unknown relevant containers block
maintenance. Configurations stay private; only a keyed fingerprint is retained.
No environment, command, stdin, log, or arbitrary Docker action is exposed.
"""
from dataclasses import dataclass,field
import hmac
import json
import os
from pathlib import Path,PurePosixPath
import re

from .docker_control import DockerControl


def _id(value):return isinstance(value,str) and re.fullmatch('[a-f0-9]{64}',value) is not None


def _path(value):
    if (not isinstance(value,str) or not value.startswith('/') or value.startswith('//')
            or any(ord(c)<32 for c in value) or '..' in value.split('/')
            or str(PurePosixPath(value))!=value):
        raise ValueError('容器挂载或批准路径无法可靠核对。')
    return PurePosixPath(value)


def _physical(path):
    # Docker daemon paths belong to the Linux target, never the Windows client.
    if os.name!='posix':return path
    try:return _path(str(Path(str(path)).resolve(strict=False)))
    except (OSError,RuntimeError):raise ValueError('容器挂载别名无法可靠核对。') from None


@dataclass(frozen=True)
class RelatedContainer:
    container_id:str
    name:str
    image_id:str
    status:str
    running:bool
    related_by:tuple
    configuration_hash:str=field(repr=False)


@dataclass(frozen=True)
class DeploymentInventorySnapshot:
    deployment_id:str
    containers:tuple
    observed_container_counts:tuple
    execution_ready:bool=field(default=False,init=False)


class DeploymentContainerInventory:
    def __init__(self,control,*,deployment_id,network_name,network_id,protected_paths,
                 expected_ids,namespace_refs,loopback_port,key):
        if (not isinstance(control,DockerControl)
                or not isinstance(deployment_id,str) or not re.fullmatch('[A-Za-z0-9._-]{1,100}',deployment_id)
                or not isinstance(network_name,str) or not re.fullmatch('siteos-conversations-[a-z0-9-]{1,64}',network_name)
                or not _id(network_id) or not isinstance(expected_ids,frozenset) or not 1<=len(expected_ids)<=128
                or any(not _id(v) for v in expected_ids)
                or not isinstance(namespace_refs,frozenset) or len(namespace_refs)>128
                or any(not isinstance(v,str) or not re.fullmatch('[A-Za-z0-9_.-]{1,128}',v) for v in namespace_refs)
                or type(loopback_port) is not int or not 1024<=loopback_port<=65535
                or not isinstance(key,bytes) or not 32<=len(key)<=512
                or not isinstance(protected_paths,tuple) or not 1<=len(protected_paths)<=32):
            raise ValueError('部署容器清单需要可信原实例、网络、路径及私有指纹密钥。')
        self.control,self.deployment_id=control,deployment_id
        self.network_name,self.network_id=network_name,network_id
        self.paths=tuple(_path(p) for p in protected_paths)
        self.physical_paths=tuple(_physical(p) for p in self.paths)
        if any(str(p)=='/' for p in self.paths):raise ValueError('不能把整个文件系统当成部署数据根。')
        self.expected_ids=expected_ids;self.refs=namespace_refs|expected_ids
        self.port,self.key=loopback_port,key

    def __repr__(self):return '<DeploymentContainerInventory private>'

    def _identities(self):
        result=self.control._run(['ps','--all','--quiet','--no-trunc'])
        if not isinstance(result.stdout,bytes) or len(result.stdout)>65536:
            raise ValueError('主机容器清单超过核对限额。')
        try:ids=result.stdout.decode('ascii').split()
        except UnicodeError:raise ValueError('主机容器清单不是完整身份。') from None
        if len(ids)>512 or len(set(ids))!=len(ids) or any(not _id(v) for v in ids):
            raise ValueError('主机容器清单无效或超过核对限额。')
        return ids

    def _related(self,row):
        config,host,settings=row.get('Config'),row.get('HostConfig'),row.get('NetworkSettings')
        mounts=row.get('Mounts')
        if (not isinstance(config,dict) or not isinstance(host,dict) or not isinstance(settings,dict)
                or not isinstance(mounts,list) or len(mounts)>128):
            raise ValueError('容器结构不足以判断是否影响当前部署。')
        labels=config.get('Labels') or {};networks=settings.get('Networks') or {}
        if not isinstance(labels,dict) or not isinstance(networks,dict) or len(networks)>64:
            raise ValueError('容器网络或归属结构无效。')
        reasons=set()
        if row['Id'] in self.expected_ids:reasons.add('expected-id')
        if labels.get('siteos.conversations.instance')==self.deployment_id:reasons.add('physical-label')
        for key in ('NetworkMode','PidMode','IpcMode'):
            value=host.get(key,'')
            if not isinstance(value,str):raise ValueError('容器命名空间结构无效。')
            if value.startswith('container:') and value[10:] in self.refs:reasons.add('namespace')
        if host.get('NetworkMode') in (self.network_name,self.network_id):reasons.add('network')
        for name,value in networks.items():
            if not isinstance(name,str) or not isinstance(value,dict):raise ValueError('容器网络身份无效。')
            if name==self.network_name or value.get('NetworkID')==self.network_id:reasons.add('network')
        resolved=[];destinations=set()
        for mount in mounts:
            if not isinstance(mount,dict) or not isinstance(mount.get('Type'),str):
                raise ValueError('容器挂载清单无效。')
            destination=str(_path(mount.get('Destination')))
            if destination in destinations:raise ValueError('容器挂载包含重复目标，不能确认身份。')
            destinations.add(destination)
            if mount['Type']=='bind':
                source=_path(mount.get('Source'))
                physical=_physical(source);resolved.append((str(source),str(physical)))
                if any(a==b or a in b.parents or b in a.parents
                       for a in (source,physical) for b in self.paths+self.physical_paths):
                    reasons.add('mount')
        ports=host.get('PortBindings') or {}
        if not isinstance(ports,dict) or len(ports)>128:raise ValueError('容器端口声明无效。')
        for values in ports.values():
            if values is None:continue
            if not isinstance(values,list) or len(values)>64:raise ValueError('容器端口声明超出范围。')
            for value in values:
                if not isinstance(value,dict):raise ValueError('容器端口声明无效。')
                if value.get('HostPort')==str(self.port):reasons.add('port')
        return tuple(sorted(reasons)),tuple(sorted(resolved))

    def _scan(self):
        if tuple(_physical(p) for p in self.paths)!=self.physical_paths:
            raise ValueError('批准存储路径的实际目标已变化。')
        identities=self._identities();found=[]
        if not self.expected_ids<=set(identities):raise ValueError('原预期容器缺失，不能确认未执行。')
        for identity in sorted(identities):
            row=self.control._inspect(identity)
            if not isinstance(row,dict) or row.get('Id')!=identity:
                raise ValueError('观察期间容器身份消失或变化。')
            reasons,resolved=self._related(row)
            if not reasons:continue
            name,image,state=row.get('Name'),row.get('Image'),row.get('State')
            if (not isinstance(name,str) or not re.fullmatch('/[A-Za-z0-9][A-Za-z0-9_.-]{0,127}',name)
                    or not isinstance(image,str) or not re.fullmatch('sha256:[a-f0-9]{64}',image)
                    or not isinstance(state,dict) or type(state.get('Running')) is not bool
                    or state.get('Status') not in ('created','running','paused','restarting','removing','exited','dead')
                    or type(state.get('Pid')) is not int or state['Pid']<0
                    or type(state.get('ExitCode')) is not int
                    or type(row.get('RestartCount')) is not int or row['RestartCount']<0):
                raise ValueError('相关容器身份或状态无效。')
            if state['Status'] in ('created','exited','dead') and (state['Running'] or state['Pid']!=0):
                raise ValueError('相关容器状态矛盾，不能确认已停止。')
            stable_state={key:state.get(key) for key in ('Status','Running','Paused','Restarting','Dead',
                'Pid','ExitCode','StartedAt','FinishedAt','OOMKilled','Error')}
            # Do not include periodic health probe logs, nor expose raw Env/Cmd.
            private={'id':identity,'name':name,'image':image,'config':row['Config'],
                'host':row['HostConfig'],'mounts':sorted(row['Mounts'],key=lambda m:m['Destination']),
                'networks':row['NetworkSettings'].get('Networks'),
                'state':stable_state,'restart_count':row['RestartCount'],'resolved_bind_sources':resolved}
            try:document=json.dumps(private,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
            except (TypeError,ValueError):raise ValueError('相关容器配置无法生成私有一致性指纹。') from None
            digest=hmac.digest(self.key,b'deployment-inventory-v1\0'+document,'sha256').hex()
            found.append(RelatedContainer(identity,name[1:],image,state['Status'],state['Running'],reasons,digest))
        if tuple(_physical(p) for p in self.paths)!=self.physical_paths:
            raise ValueError('观察期间批准路径的实际目标发生变化。')
        return tuple(found),len(identities)

    def observe(self):
        before,n1=self._scan();after,n2=self._scan()
        if before!=after:raise ValueError('两次观察期间相关资源发生变化，未授予恢复权限。')
        return DeploymentInventorySnapshot(self.deployment_id,after,(n1,n2))
