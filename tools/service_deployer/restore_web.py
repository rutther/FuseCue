"""PC restore admission/status UI. No archive, SQL, vault or Docker access."""
import secrets
import time
from django.core import signing
from django.http import HttpResponse
from django.shortcuts import render,redirect
from django.views.decorators.http import require_GET,require_POST
from . import web,backup_web
from .recovery_web import _binding,_fields,_operation
from .agent_rpc import AgentUnavailable
from .state import InstallConflict
from .control_protocol import restore_reference

SALT='installer-restore-intent-v1'
FOLLOWUP_SALT='installer-restore-followup-v1'
LABELS={'queued':'还原已排队','running':'正在还原','needs_recovery':'原任务待核对',
        'awaiting_activation':'数据已还原，等待启用','awaiting_cutover':'本地已启用，等待业务切换'}
FOLLOWUP_LABELS={'queued':'核对已排队','running':'正在核对原任务','succeeded':'原任务核对完成',
                 'failed':'本次核对未完成','needs_recovery':'本次核对需要查回'}


def _base(operation):return '/operations/'+operation['id']+'/restores/'
def _source_url(operation,backup_id):return backup_web._base(operation)+str(backup_id)+'/restore/'


def _client():
    if not web._runtime.restore_control or web._runtime.agent_client is None:
        raise AgentUnavailable('目标代理当前未开放还原管理。')
    return web._runtime.agent_client


def _restore_context(request,installation_id):
    catalog=_client().call('catalog',{})
    if catalog.get('instance_id')!=web._runtime.storage.target_instance:
        raise InstallConflict('还原来源入口与当前管理实例不同。')
    reference=restore_reference((catalog.get('restore_control') or {}).get('reference'))
    if reference is None:return _operation(installation_id)
    if reference['installation_id']!=str(installation_id):
        raise InstallConflict('当前来源引用不属于此还原记录。')
    return {'id':reference['installation_id'],'source_reference':reference,
        'plan':{'instance_id':reference['business_instance_id']}}


def _source(request,installation_id,backup_id):
    operation=_restore_context(request,str(installation_id))
    row=backup_web._record(request,operation,backup_id)
    if row['status']!='succeeded':raise InstallConflict('来源备份尚未完成。')
    return operation,row


def _capability(backup_id):
    value=_client().call('restore_capability',{'source_backup_id':str(backup_id)})
    if value.get('source_backup_id')!=str(backup_id) or value.get('protocol')!=1:
        raise InstallConflict('还原来源能力不匹配。')
    targets=[row for row in value['targets'] if row['expires_at']>time.time()]
    return value.get('supported') is True and bool(targets),targets


def _error(request,*,operation=None,backup_id=None,intent='',unavailable=False):
    return render(request,'installer/restore_error.html',{'operation':operation,'backup_id':backup_id,
        'intent':intent,'unavailable':unavailable,'history_url':_base(operation) if operation else '/',
        'submit_url':_source_url(operation,backup_id)+'create/' if operation and backup_id else ''},
        status=503 if unavailable else 400)


@web.guarded
@require_GET
def prepare(request,installation_id,backup_id):
    try:
        operation,source=_source(request,installation_id,backup_id)
        supported,targets=_capability(backup_id)
        return render(request,'installer/restore_prepare.html',{'operation':operation,'source':source,
            'supported':supported,'targets':targets,'review_url':_source_url(operation,backup_id)+'review/',
            'history_url':_base(operation),'backup_url':backup_web._base(operation)+source['id']+'/'})
    except AgentUnavailable:raise
    except (InstallConflict,ValueError,KeyError,TypeError):return HttpResponse('来源备份或安装范围无效。',status=404)


@web.guarded
@require_POST
def review(request,installation_id,backup_id):
    operation=None
    try:
        _fields(request,('target_id',));operation,source=_source(request,installation_id,backup_id)
        supported,targets=_capability(backup_id)
        target=next((row for row in targets if row['id']==request.POST.get('target_id')),None)
        if not supported or target is None:raise ValueError('还原目标不可用。')
        intent=signing.dumps({'installation':operation['id'],'backup':source['id'],'target':target['id'],
            'session':_binding(request)['session_digest'],'key':'restore-web-'+secrets.token_hex(24)},salt=SALT)
        return render(request,'installer/restore_review.html',{'operation':operation,'source':source,'target':target,
            'intent':intent,'submit_url':_source_url(operation,backup_id)+'create/',
            'back_url':_source_url(operation,backup_id)})
    except AgentUnavailable:return _error(request,operation=operation,backup_id=str(backup_id),unavailable=True)
    except (InstallConflict,ValueError,KeyError,TypeError):return _error(request,operation=operation,backup_id=str(backup_id))


@web.guarded
@require_POST
def create(request,installation_id,backup_id):
    operation=None;intent=request.POST.get('intent','')
    try:
        _fields(request,('intent','confirmed'))
        if request.POST.get('confirmed')!='yes':raise ValueError('请确认还原影响。')
        operation=_restore_context(request,str(installation_id));binding=_binding(request)
        data=signing.loads(intent,salt=SALT)
        if (not isinstance(data,dict) or data.get('installation')!=operation['id']
                or data.get('backup')!=str(backup_id) or data.get('session')!=binding['session_digest']):
            raise ValueError('还原确认不属于当前来源、安装和会话。')
        client=_client();row=client.call('restore_request_key',{'request_key':data['key'],**binding})
        if row is None:
            signing.loads(intent,salt=SALT,max_age=600)
            _source(request,installation_id,backup_id)
            row=client.call('restore_create',{'request_key':data['key'],'source_backup_id':str(backup_id),
                'target_id':data['target'],**binding})
        if (row.get('installation_id')!=operation['id'] or row.get('source_backup_id')!=str(backup_id)
                or row.get('target_id')!=data['target']):raise InstallConflict('还原响应目标不匹配。')
        return redirect(_base(operation)+row['id']+'/')
    except AgentUnavailable:return _error(request,operation=operation,backup_id=str(backup_id),intent=intent,unavailable=True)
    except (InstallConflict,ValueError,TypeError,KeyError,signing.BadSignature):return _error(request,operation=operation,backup_id=str(backup_id))


@web.guarded
@require_GET
def history(request,installation_id):
    try:
        operation=_restore_context(request,str(installation_id))
        page=_client().call('restore_records',{'installation_id':operation['id'],
            'cursor':request.GET.get('cursor') or None,**_binding(request)})
        rows=[{**row,'status_label':LABELS.get(row['status'],'状态待核对')} for row in page['records']]
        return render(request,'installer/restores.html',{'operation':operation,'page':{**page,'records':rows},
            'base_url':_base(operation),'backup_url':'' if operation.get('source_reference') else backup_web._base(operation)})
    except AgentUnavailable:raise
    except (InstallConflict,ValueError,KeyError,TypeError):return HttpResponse('还原历史或分页范围无效。',status=404)


@web.guarded
@require_GET
def detail(request,installation_id,restore_id):
    try:
        operation=_restore_context(request,str(installation_id))
        row=_client().call('restore_record',{'installation_id':operation['id'],'id':str(restore_id),**_binding(request)})
        if row.get('id')!=str(restore_id) or row.get('installation_id')!=operation['id']:
            raise InstallConflict('还原响应与当前安装不匹配。')
        latest=None
        if web._runtime.restore_reconcile:
            latest=_client().call('restore_resume_latest',{'installation_id':operation['id'],'restore_id':row['id'],**_binding(request)})
            if latest and (latest.get('restore_id')!=row['id'] or latest.get('installation_id')!=operation['id']):
                raise InstallConflict('原任务核对记录范围不匹配。')
        processing=bool(latest and latest['status'] in ('queued','running'))
        can_reconcile=web._runtime.restore_reconcile and row['status']=='needs_recovery' and row['phase']=='inspect_required' and not processing
        intent=signing.dumps({'installation':operation['id'],'restore':row['id'],'epoch':row['epoch'],
            'session':_binding(request)['session_digest'],'key':'restore-followup-'+secrets.token_hex(24)},salt=FOLLOWUP_SALT) if can_reconcile else ''
        from .activation_web import context as activation_context
        from .upgrade_web import _base as upgrade_base
        return render(request,'installer/restore_detail.html',{'operation':operation,'restore':row,
            'title':LABELS.get(row['status'],'状态待核对'),'pending':row['status'] in ('queued','running') or processing,
            'followup':latest,'followup_label':FOLLOWUP_LABELS.get(latest['status'],'状态待核对') if latest else '',
            'can_reconcile':can_reconcile,'followup_intent':intent,'reconcile_url':_base(operation)+row['id']+'/reconcile/',
            'history_url':_base(operation),'source_url': '' if operation.get('source_reference') else backup_web._base(operation)+row['source_backup_id']+'/',
            'upgrade_url':upgrade_base(row['deployment_id']) if web._runtime.upgrade_reviews and row.get('deployment_id') else '',
            **activation_context(request,operation,row,latest)})
    except AgentUnavailable:raise
    except (InstallConflict,ValueError,KeyError,TypeError):return HttpResponse('还原记录不存在或不属于当前安装。',status=404)


@web.guarded
@require_POST
def reconcile(request,installation_id,restore_id):
    intent=request.POST.get('intent','');operation=None
    try:
        _fields(request,('intent','confirmed'))
        if request.POST.get('confirmed')!='yes':raise ValueError('请确认处理原任务。')
        operation=_restore_context(request,str(installation_id));binding=_binding(request)
        data=signing.loads(intent,salt=FOLLOWUP_SALT)
        if (not isinstance(data,dict) or data.get('installation')!=operation['id'] or data.get('restore')!=str(restore_id)
                or data.get('session')!=binding['session_digest'] or type(data.get('epoch')) is not int or data['epoch']<1):
            raise ValueError('本次核对确认不属于当前安装、原任务或会话。')
        client=_client();queued=client.call('restore_resume_key',{'request_key':data['key'],**binding})
        if queued is None:
            signing.loads(intent,salt=FOLLOWUP_SALT,max_age=600)
            if not web._runtime.restore_reconcile:raise ValueError('此版本尚未开放原任务核对。')
            row=client.call('restore_record',{'installation_id':operation['id'],'id':str(restore_id),**binding})
            if row.get('id')!=str(restore_id) or row.get('installation_id')!=operation['id'] or row.get('status')!='needs_recovery' or row.get('epoch')!=data['epoch']:
                raise ValueError('原任务状态或代次已变化。')
            queued=client.call('restore_reconcile_original',{'installation_id':operation['id'],'id':str(restore_id),
                'expected_epoch':data['epoch'],'request_key':data['key'],'confirmation':'RECONCILE ORIGINAL RESTORE',**binding})
        if (queued.get('restore_id')!=str(restore_id) or queued.get('installation_id')!=operation['id']
                or queued.get('action')!='reconcile_original' or queued.get('expected_epoch')!=data['epoch']):
            raise InstallConflict('核对响应不属于本次原任务。')
        return redirect(_base(operation)+str(restore_id)+'/')
    except AgentUnavailable:
        return render(request,'installer/restore_followup_error.html',{'intent':intent,'unavailable':True,
            'back_url':_base(operation)+str(restore_id)+'/' if operation else '/', 'submit_url':request.path},status=503)
    except (InstallConflict,ValueError,KeyError,TypeError,signing.BadSignature):
        return render(request,'installer/restore_followup_error.html',{'unavailable':False,
            'back_url':_base(operation)+str(restore_id)+'/' if operation else '/'},status=400)
