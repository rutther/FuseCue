"""Retry existing exact maintenance sessions without a browser or login.

Epoch and due time fence restart. Restrictive captured-ticket hash batches
prevent a late worker from revoking a newer ticket even for the same login.
"""
from datetime import timedelta
from django.db import transaction
from django.db.models import Max,Q
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from pluginhost.models import ServiceMaintenanceSession,ServiceMaintenanceTicket
from .client import ControlClient,InstallationUnavailable,target
from .requests import _no_outer_transaction

def enqueue_locked(row,*,close=False,now=None):
    """Caller owns the row transaction/lock; no remote IO occurs here."""
    if row.state=='closed':return
    row.epoch+=1;row.state='revoking';row.revoke_close=row.revoke_close or close
    row.revoke_after=now or timezone.now();row.revoke_error=''
    row.save(update_fields=['epoch','state','revoke_close','revoke_after','revoke_error','updated_at'])

def enqueue_logout(*,actor_id,login_digest):
    _no_outer_transaction()
    with transaction.atomic():
        rows=list(ServiceMaintenanceSession.objects.select_for_update().filter(
            actor_id=actor_id,login_digest=login_digest).exclude(state='closed').order_by('pk'))
        for row in rows:enqueue_locked(row,close=True)
    return len(rows)

def _valid_reply(value):
    return (isinstance(value,dict) and set(value)=={'state','count'} and value['state']=='revoked'
            and type(value['count']) is int and value['count']>=0)

@sensitive_variables()
def process_maintenance_revocation(identity,*,now=None,client=None,selected=None,force=False):
    _no_outer_transaction();clock=now or timezone.now()
    with transaction.atomic():
        row=ServiceMaintenanceSession.objects.select_for_update().get(pk=identity)
        if row.state!='revoking':return {'status':'busy'}
        if not force and row.revoke_after is not None and row.revoke_after>clock:return {'status':'busy'}
        row.epoch+=1;row.revoke_attempts+=1;row.revoke_after=clock+timedelta(seconds=60)
        row.save(update_fields=['epoch','revoke_attempts','revoke_after','updated_at'])
        epoch=row.epoch
        upper=ServiceMaintenanceTicket.objects.filter(session=row).aggregate(value=Max('pk'))['value'] or 0
    hints={'actor_hint':row.actor_hint,'session_hint':row.session_hint};error=''
    try:
        selected=selected or target(row.target_key)
        if selected.instance_id!=row.target_instance:
            error='target_changed';raise ValueError('原目标身份变化。')
        client=client or ControlClient(selected)
        catalog=client.catalog();completed=catalog.get('completed_installation')
        if (catalog.get('instance_id')!=row.target_instance or not isinstance(completed,dict)
                or completed.get('id')!=str(row.installation_id)):
            error='target_changed';raise ValueError('原安装身份尚未匹配。')
        after=0
        while True:
            batch=list(ServiceMaintenanceTicket.objects.filter(session_id=identity,pk__gt=after,pk__lte=upper)
                       .order_by('pk').values_list('pk','ticket_hash')[:100])
            if not batch:break
            if not ServiceMaintenanceSession.objects.filter(pk=identity,state='revoking',epoch=epoch).exists():
                return {'status':'busy'}
            value=client._call('upgrade_authority_revoke_session',hints|{'ticket_hashes':[v for _,v in batch]})
            if not _valid_reply(value):
                error='invalid_response';raise ValueError('撤权结果尚未确认。')
            if not ServiceMaintenanceSession.objects.filter(pk=identity,state='revoking',epoch=epoch).update(
                    revoke_after=(now or timezone.now())+timedelta(seconds=60)):
                return {'status':'busy'}
            after=batch[-1][0]
        if not upper and row.grant_id is not None:
            value=client._call('upgrade_authority_revoke',hints|{'grant_id':str(row.grant_id)})
            if value!={'grant_id':str(row.grant_id),'state':'revoked'}:
                error='invalid_response';raise ValueError('原授权撤销尚未确认。')
    except (InstallationUnavailable,ValueError,PermissionError) as failure:
        error=error or ('target_unavailable' if isinstance(failure,InstallationUnavailable) else 'target_rejected')
        delay=min(900,15*2**min(row.revoke_attempts-1,6))
        ServiceMaintenanceSession.objects.filter(pk=identity,state='revoking',epoch=epoch).update(
            revoke_after=(now or timezone.now())+timedelta(seconds=delay),revoke_error=error)
        return {'status':'retained','error':error}
    changed=ServiceMaintenanceSession.objects.filter(pk=identity,state='revoking',epoch=epoch).update(
        state='closed' if row.revoke_close else 'open',grant_id=None,actor_digest='',root_session_digest='',
        ticket_hash='',revoke_after=None,revoke_error='',updated_at=now or timezone.now())
    return {'status':'completed' if changed else 'busy'}

def drain_maintenance_revocations(*,limit=20,now=None,stopped=lambda:False):
    _no_outer_transaction()
    if type(limit) is not int or not 1<=limit<=100:raise ValueError('撤权批次应为1至100。')
    clock=now or timezone.now()
    ids=list(ServiceMaintenanceSession.objects.filter(state='revoking').filter(
        Q(revoke_after__isnull=True)|Q(revoke_after__lte=clock)).order_by('revoke_after','pk').values_list('pk',flat=True)[:limit])
    result={'completed':0,'retained':0,'busy':0}
    for identity in ids:
        if stopped():break
        result[process_maintenance_revocation(identity,now=now)['status']]+=1
    return result
