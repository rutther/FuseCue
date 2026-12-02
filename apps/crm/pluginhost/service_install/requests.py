"""Durable host request identity/leases; target engine owns actual installation."""
from datetime import timedelta
import hashlib
import json
import re
import uuid
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from pluginhost.models import ServiceInstallRequest
from pluginhost.operations import _authorized_actor
from .client import ControlClient,target,InstallationUnavailable


class InstallRequestConflict(ValueError):
    pass


def authorize(actor):
    if not _authorized_actor(actor.pk,site_action=False):
        raise PermissionDenied('当前账号没有部署级服务安装权限。')


def _fingerprint(plan):
    try:
        allowed={'instance_id','release_digest','storage','storage_identity','database_mode','database_connection','public_url'}
        if not isinstance(plan,dict) or set(plan)-allowed:
            raise ValueError()
        def public(value,depth=0):
            if depth>5:
                raise ValueError()
            if isinstance(value,dict):
                for key,child in value.items():
                    if not isinstance(key,str) or any(word in key.lower() for word in ('password','secret','token','credential')):
                        raise ValueError()
                    public(child,depth+1)
            elif type(value) not in (str,int,bool,type(None)):
                raise ValueError()
        public(plan)
        body=json.dumps(plan,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
        if len(body)>16384:
            raise ValueError()
        return hashlib.sha256(body).hexdigest()
    except (ValueError,TypeError,UnicodeError,RecursionError):
        raise InstallRequestConflict('安装计划无效。') from None


def _owned(actor,identity,*,lock=False):
    authorize(actor)
    rows=ServiceInstallRequest.objects.select_for_update() if lock else ServiceInstallRequest.objects
    row=rows.filter(pk=identity,actor_id=actor.pk).first()
    if row is None:
        raise PermissionDenied('安装请求不存在或不属于当前操作人。')
    configured=target(row.target_key)
    if configured.instance_id!=row.target_instance:
        raise InstallRequestConflict('目标实例配置已改变，不能向替换后的实例提交或读取原请求。')
    return row,configured


@transaction.atomic
def prepare(actor,*,identity,target_key,plan):
    authorize(actor)
    identity=uuid.UUID(str(identity))
    selected=target(target_key)
    if not isinstance(plan,dict) or plan.get('instance_id')!=selected.instance_id:
        raise InstallRequestConflict('安装计划实例与目标不一致。')
    fingerprint=_fingerprint(plan)
    record,created=ServiceInstallRequest.objects.get_or_create(pk=identity,defaults={
        'actor_id':actor.pk,'target_key':selected.key,'target_instance':selected.instance_id,
        'request_key':'host-install-'+identity.hex,'plan':plan,'plan_sha256':fingerprint})
    if not created and (record.actor_id!=actor.pk or record.target_key!=selected.key
            or record.target_instance!=selected.instance_id or record.plan_sha256!=fingerprint):
        raise InstallRequestConflict('该请求标识已用于其他操作人、目标或计划。')
    return record


def _no_outer_transaction():
    if transaction.get_connection().in_atomic_block:
        raise InstallRequestConflict('安装控制通信必须在请求事务之外执行。')


def _active(record):
    return record.state=='submitting' and record.started_at>timezone.now()-timedelta(seconds=60)


def _adopt(actor,identity,remote,*,revision,lease=None):
    try:
        remote_id=uuid.UUID(remote['id'])
        status,phase=remote['status'],remote['phase']
        error=remote.get('error_code') or ''
        if (status not in ('queued','running','succeeded','needs_recovery','failed')
                or phase not in ('queued','preflight','provision','migrate','initialize','health')
                or not isinstance(error,str) or not re.fullmatch('[a-z_]{0,50}',error)):
            raise ValueError()
        fingerprint=_fingerprint(remote['plan'])
        from pluginhost.deployment_protocol import installation_origin
        origin=installation_origin(remote.get('application_origin'),str(remote_id))
        if origin is not None and status!='succeeded':raise ValueError()
    except (ValueError,TypeError,KeyError):
        raise InstallationUnavailable('目标安装结果格式无效；请继续核对原请求。') from None
    with transaction.atomic():
        current,_=_owned(actor,identity,lock=True)
        if (current.revision!=revision or (lease is not None and current.lease!=lease)
                or fingerprint!=current.plan_sha256 or (current.remote_id and current.remote_id!=remote_id)):
            raise InstallRequestConflict('安装请求已改变或远端任务不匹配，旧结果未覆盖当前记录。')
        current.remote_id,current.remote_status,current.remote_phase,current.remote_error=remote_id,status,phase,error
        current.state=status if status in ('succeeded','needs_recovery','failed') else 'accepted'
        current.lease,current.started_at=None,None
        current.revision+=1
        current.save()
        if origin is not None:current.application_origin=origin
        return current


@sensitive_variables()
def submit(actor,identity,initialization):
    _no_outer_transaction()
    with transaction.atomic():
        record,selected=_owned(actor,identity,lock=True)
        if _active(record):
            raise InstallRequestConflict('安装请求正在提交，请查看原任务。')
        if record.state in ('accepted','succeeded','needs_recovery','failed'):
            return record
        lease=uuid.uuid4()
        record.state,record.lease,record.started_at='submitting',lease,timezone.now()
        record.revision+=1
        record.save()
    try:
        client=ControlClient(selected)
        # Recover an accepted-but-lost response before considering another
        # explicit POST of the SAME request key. GET refresh never queues.
        remote=client.request(record.request_key)
        if remote is None:
            remote=client.queue(record.request_key,record.plan,initialization)
        return _adopt(actor,record.pk,remote,revision=record.revision,lease=lease)
    except Exception:
        ServiceInstallRequest.objects.filter(pk=record.pk,revision=record.revision,lease=lease).update(
            state='unknown',lease=None,started_at=None,revision=record.revision+1,updated_at=timezone.now())
        # No provider response, initializer, exception or password is persisted.
        # The caller obtains the record rather than a fabricated failed task.
        return ServiceInstallRequest.objects.get(pk=record.pk)


def refresh(actor,identity):
    _no_outer_transaction()
    record,selected=_owned(actor,identity)
    if _active(record):
        return record
    client=ControlClient(selected)
    remote=client.operation(record.remote_id) if record.remote_id else client.request(record.request_key)
    if remote is None:
        if record.state=='submitting':
            ServiceInstallRequest.objects.filter(pk=record.pk,revision=record.revision).update(
                state='unknown',lease=None,started_at=None,revision=record.revision+1,updated_at=timezone.now())
            return ServiceInstallRequest.objects.get(pk=record.pk)
        return record
    return _adopt(actor,record.pk,remote,revision=record.revision)
