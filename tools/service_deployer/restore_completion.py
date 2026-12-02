"""Read-only evidence for a completed fixed restore whose reply was lost."""
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import stat
import time
import re

from .backup_archive import _digest

from .backup_requests import _identity
from .state import InstallConflict
from .storage import _checked_directory


def _signature(info):
    # CPython 3.12 Windows fstat's legacy ctime may follow mtime, while
    # path stat reports creation time. Compare explicit birthtime there;
    # Linux must retain metadata-change time as part of the mutation guard.
    changed='st_birthtime_ns' if os.name=='nt' and hasattr(info,'st_birthtime_ns') else 'st_ctime_ns'
    return tuple(getattr(info,key) for key in ('st_dev','st_ino','st_size','st_mtime_ns',changed,'st_mode','st_uid','st_gid'))


def read_service_receipt(data,request_id,binding,key,max_bytes,*,uid=10001,activation_epoch=None):
    identity=_identity(request_id)
    if (binding.restore_request_id!=identity or not isinstance(key,bytes) or len(key)!=32
            or type(max_bytes) is not int or not 1024**2<=max_bytes<=1024**4
            or (activation_epoch is not None and (type(activation_epoch) is not int or not 1<=activation_epoch<2**63-1))):
        raise ValueError('原包内恢复凭据核对参数无效。')
    data=_checked_directory(Path(data));state=_checked_directory(data/'state')
    path=state/'install.sqlite3';info=path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or not 0<info.st_size<=32*1024**2
            or (os.name=='posix' and (info.st_uid!=uid or info.st_mode&0o022
                or state.stat().st_uid!=uid or state.stat().st_mode&0o077))
            or any(Path(str(path)+suffix).exists() for suffix in ('-wal','-shm','-journal'))):
        raise InstallConflict('原包内维护记录不是已关闭的私有普通数据库，未接管。')
    before=_signature(info)
    expected={'instance_id':binding.business_instance_id,'request_digest':hashlib.sha256(json.dumps({
        'kind':'restore','root':'/var/lib/conversations/recovery','media':'/var/lib/conversations/media',
        'key_fingerprint':hashlib.sha256(key).hexdigest(),'max_bytes':max_bytes,
        'source':binding.archive_sha256,'release':binding.release_digest},sort_keys=True,separators=(',',':')).encode()).hexdigest()}
    try:
        db=sqlite3.connect(path.as_uri()+'?mode=ro&immutable=1',uri=True,timeout=1)
        try:
            db.row_factory=sqlite3.Row;deadline=time.monotonic()+3
            db.set_progress_handler(lambda:int(time.monotonic()>deadline),1000)
            db.execute('PRAGMA query_only=ON')
            if db.execute('PRAGMA quick_check(1)').fetchone()[0]!='ok':raise ValueError()
            rows=db.execute('SELECT id,kind,state,phase,epoch,updated_at,plan FROM maintenance_operation WHERE request_key=? LIMIT 2',[identity]).fetchall()
            if len(rows)!=1:raise ValueError()
            row=rows[0]
            if (json.loads(row['plan'])!=expected or row['kind']!='restore'
                    or row['state']!=('awaiting_activation' if activation_epoch is None else 'succeeded')
                    or row['phase']!=('verified' if activation_epoch is None else 'complete')
                    or type(row['epoch']) is not int or row['epoch']<1
                    or (activation_epoch is not None and row['epoch']!=activation_epoch+1)
                    or type(row['updated_at']) not in (int,float) or not math.isfinite(row['updated_at'])):
                raise ValueError()
            _identity(row['id']);result={name:row[name] for name in ('id','kind','state','phase','epoch','updated_at')}
        finally:db.close()
    except (sqlite3.Error,ValueError,KeyError,TypeError):
        raise InstallConflict('原包内维护记录尚无绑定原请求的认证完成事实。') from None
    if _signature(path.lstat())!=before or any(Path(str(path)+suffix).exists() for suffix in ('-wal','-shm','-journal')):
        raise InstallConflict('原包内维护记录在读取期间已变化。')
    return result


def verify_restored_data(pg,identifier,values,binding,receipt,media_root,manifest,max_bytes,*,local_enabled=False):
    """Fixed readonly PG snapshot plus authenticated references and file bytes."""
    database=values.get('database')
    if (not isinstance(identifier,str) or not re.fullmatch('[a-f0-9]{64}',identifier)
            or not isinstance(database,str) or not re.fullmatch('conv_[a-f0-9]{24}',database)
            or type(max_bytes) is not int or max_bytes<1 or type(local_enabled) is not bool):
        raise ValueError('原恢复数据只读检查参数无效。')
    query="""SELECT json_build_object(
      'installation',(SELECT json_build_object('operation_id',operation_id::text,'instance_id',instance_id,
        'release_digest',release_digest) FROM identity_serviceinstallation WHERE id=1),
      'volume',(SELECT json_build_object('root_path',root_path,'device',device,'inode',inode,
        'maintenance_id',maintenance_id::text) FROM identity_mediavolume WHERE id=1),
      'references',(SELECT coalesce(json_agg(r),'[]'::json) FROM (SELECT id,storage_ref,status,size_bytes,sha256
        FROM conversation_attachment WHERE storage_ref!='' ORDER BY id LIMIT 100001) r),
      'uploads',(SELECT coalesce(json_agg(u),'[]'::json) FROM (SELECT replace(u.id::text,'-','') AS id,
        u.attachment_id,a.size_bytes AS attachment_size,u.state FROM identity_mediaupload u
        JOIN conversation_attachment a ON a.id=u.attachment_id ORDER BY u.id LIMIT 100001) u),
      'usage_consistent',NOT EXISTS(SELECT 1 FROM identity_mediaquota q WHERE
        q.used_bytes IS DISTINCT FROM (SELECT coalesce(sum(a.size_bytes),0) FROM identity_mediaupload u
          JOIN conversation_attachment a ON a.id=u.attachment_id WHERE u.workspace_id=q.workspace_id AND u.state='ready')
        OR q.reserved_bytes IS DISTINCT FROM (SELECT coalesce(sum(a.size_bytes),0) FROM identity_mediaupload u
          JOIN conversation_attachment a ON a.id=u.attachment_id WHERE u.workspace_id=q.workspace_id AND u.state!='ready'))
        AND NOT EXISTS(SELECT 1 FROM identity_mediaupload u WHERE NOT EXISTS(SELECT 1 FROM identity_mediaquota q WHERE q.workspace_id=u.workspace_id))
        AND (SELECT reserved_bytes=(SELECT coalesce(sum(reserved_bytes),0) FROM identity_mediaquota)
          AND reserved_files=(SELECT count(*) FROM identity_mediaupload WHERE state!='ready') FROM identity_mediavolume WHERE id=1),
      'channels_paused',NOT EXISTS(SELECT 1 FROM conversation_account WHERE send_enabled OR receive_enabled),
      'no_claimed',NOT EXISTS(SELECT 1 FROM conversation_delivery_attempt WHERE status='claimed'),
      'no_writers',NOT EXISTS(SELECT 1 FROM identity_mediaupload WHERE state='writing'),
      'no_other_sessions',NOT EXISTS(SELECT 1 FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid()))"""
    result=pg._run(['exec','--env','PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=3000 -c lock_timeout=1000',
        identifier,'psql','-X','-A','-t','-q','-U','postgres','-d',database,'-v','ON_ERROR_STOP=1','-c',query],timeout=15)
    if not isinstance(result.stdout,bytes) or len(result.stdout)>32*1024**2:
        raise InstallConflict('原恢复数据元信息超过只读核对范围。')
    try:
        sample=json.loads(result.stdout);root=_checked_directory(Path(media_root));info=root.stat()
        expected_identity={'operation_id':binding.origin_installation_id,'instance_id':binding.business_instance_id,'release_digest':binding.release_digest}
        metadata=manifest['metadata']
        if (sample['installation']!=expected_identity or sample['volume']!={'root_path':'/var/lib/conversations/media',
                'device':info.st_dev,'inode':str(info.st_ino),'maintenance_id':None if local_enabled else receipt['id']}
                or any(metadata[key]!=value for key,value in (('installation_id',binding.origin_installation_id),
                    ('instance_id',binding.business_instance_id),('release_digest',binding.release_digest)))
                or any(sample[key] is not True for key in ('usage_consistent','channels_paused','no_claimed','no_writers','no_other_sessions'))
                or sample['references']!=metadata['volume']['references']
                or not isinstance(sample['uploads'],list) or len(sample['uploads'])>100000):
            raise ValueError()
        uploads={row['id']:row for row in sample['uploads']}
        if len(uploads)!=len(sample['uploads']):raise ValueError()
        members={row['name'][6:]:row for row in manifest['members'] if row['name'].startswith('media/')}
        if any(not re.fullmatch('[a-f0-9]{32}\\.(blob|part)',name) or type(row['size']) is not int
                or row['size']<0 for name,row in members.items()) or sum(row['size'] for row in members.values())>max_bytes:
            raise ValueError()
        if set(os.listdir(root))!=set(members):raise ValueError()
        for name,row in members.items():
            upload=uploads[name[:32]]
            if row['size']>upload['attachment_size']:raise ValueError()
            path=root/name;fd=os.open(path,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0)|getattr(os,'O_NONBLOCK',0))
            with os.fdopen(fd,'rb') as stream:
                before=os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_nlink!=1 or before.st_size!=row['size']:raise ValueError()
                size,digest=_digest(stream,row['size'])
                if (size,digest)!=(row['size'],row['sha256']) or _signature(os.fstat(stream.fileno()))!=_signature(before):raise ValueError()
            if _signature(path.lstat())!=_signature(before):raise ValueError()
        for ref in sample['references']:
            member=members[ref['storage_ref']];upload=uploads[ref['storage_ref'][:32]]
            if upload['attachment_id']!=ref['id'] or (ref['status']=='ready' and
                    (member['size'],member['sha256'])!=(ref['size_bytes'],ref['sha256'])):
                raise ValueError()
    except (ValueError,KeyError,TypeError,OSError):
        raise InstallConflict('原恢复数据库、冻结、配额或附件引用/字节未核对通过，未激活业务。') from None


def _application_snapshot(pg,identifier,values,*,native=False,empty_media=False):
    """One fixed readonly SQL snapshot; no caller-selected SQL or credentials."""
    database=values.get('database')
    if (type(empty_media) is not bool or empty_media and not native
            or not isinstance(identifier,str) or not re.fullmatch('[a-f0-9]{64}',identifier)
            or not isinstance(database,str) or not re.fullmatch('conv_[a-f0-9]{24}',database)):
        raise ValueError('本地应用数据库核对身份无效。')
    query="""SELECT json_build_object(
      'installation',(SELECT json_build_object('operation_id',operation_id::text,'instance_id',instance_id,
        'release_digest',release_digest) FROM identity_serviceinstallation WHERE id=1),
      'volume',(SELECT json_build_object('root_path',root_path,'device',device,'inode',inode,
        'maintenance_id',maintenance_id::text) FROM identity_mediavolume WHERE id=1),
      'channels_paused',NOT EXISTS(SELECT 1 FROM conversation_account WHERE send_enabled OR receive_enabled),
      'no_claimed',NOT EXISTS(SELECT 1 FROM conversation_delivery_attempt WHERE status='claimed')"""
    if native:
        query+=""",'native',(SELECT json_build_object('operation_id',operation_id::text,
          'instance_id',instance_id,'release_digest',release_digest,'epoch',epoch)
          FROM siteos_deployment.install_fence),
          'initialization_fingerprint',(SELECT fingerprint FROM identity_serviceinstallation WHERE id=1),
          'fence_owned',(SELECT count(*)=1 AND bool_and(
            n.nspowner=d.datdba AND obj_description(n.oid,'pg_namespace')='siteos.conversations.install_fence.v1')
            FROM pg_namespace n JOIN pg_database d ON d.datname=current_database()
            WHERE n.nspname='siteos_deployment'),
          'no_writers',NOT EXISTS(SELECT 1 FROM identity_mediaupload WHERE state='writing'),
          'no_other_sessions',NOT EXISTS(SELECT 1 FROM pg_stat_activity
            WHERE datname=current_database() AND pid<>pg_backend_pid() AND backend_type='client backend')"""
    if empty_media:
        query+=",'empty_media',NOT EXISTS(SELECT 1 FROM identity_mediaupload) AND NOT EXISTS(SELECT 1 FROM conversation_attachment)"
    query+=')'
    response=pg._run(['exec','--env','PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=3000 -c lock_timeout=1000',
        identifier,'psql','-X','-A','-t','-q','-U','postgres','-d',database,'-v','ON_ERROR_STOP=1','-c',query],timeout=15)
    if not isinstance(response.stdout,bytes) or len(response.stdout)>8192:
        raise InstallConflict('本地应用身份核对响应超出范围。')
    def unique(pairs):
        result={}
        for key,value in pairs:
            if key in result:raise ValueError('重复身份字段。')
            result[key]=value
        return result
    try:return json.loads(response.stdout,object_pairs_hook=unique)
    except (ValueError,TypeError):
        raise InstallConflict('本地应用身份核对响应无效。') from None


def verify_local_application_state(pg,identifier,values,binding,media_root):
    """Original local-only identity; legitimate writes need not match a backup."""
    try:
        sample=_application_snapshot(pg,identifier,values)
        info=_checked_directory(Path(media_root)).stat()
        expected={'installation':{'operation_id':binding.origin_installation_id,'instance_id':binding.business_instance_id,
            'release_digest':binding.release_digest},'volume':{'root_path':'/var/lib/conversations/media',
                'device':info.st_dev,'inode':str(info.st_ino),'maintenance_id':None},'channels_paused':True,'no_claimed':True}
        if sample!=expected or sample['channels_paused'] is not True or sample['no_claimed'] is not True:raise ValueError()
    except (ValueError,KeyError,TypeError,OSError):
        raise InstallConflict('本地应用身份、附件目录或渠道暂停状态未核对通过。') from None


def verify_current_application_state(pg,identifier,values,version,media_root,initialization_fingerprint,*,quiescent=False,
        allow_uninitialized_media=False):
    """Prove a typed current head without changing original restore provenance.

    The caller obtains ``version`` from the authenticated root journal under its
    operation lease. This observation alone never authorizes an upgrade, adopts
    a new release or verifies the complete physical schema (the native fixed job
    independently verifies that schema before its atomic transition).
    """
    from .application_versions import ApplicationVersion
    from .application_version_origin import NativeApplicationHead
    if (not isinstance(version,ApplicationVersion) or type(quiescent) is not bool
            or not isinstance(initialization_fingerprint,str)
            or not re.fullmatch('[a-f0-9]{64}',initialization_fingerprint)):
        raise ValueError('当前应用核对需要认证版本和原初始化身份。')
    expected=NativeApplicationHead(version.installation_id,version.business_instance_id,
        version.release_digest,version.pg_epoch,initialization_fingerprint)
    return _verify_application_native_head(pg,identifier,values,expected,media_root,quiescent=quiescent,
        allow_uninitialized_media=allow_uninitialized_media,require_paused=quiescent)


def verify_transition_application_state(pg,identifier,values,transition,media_root,
        initialization_fingerprint,*,side,quiescent=False,allow_uninitialized_media=False):
    """Observe a private original transition, never publish/adopt a Root head.

    The caller authenticates the original transition and separately checks its
    native receipt/schema and full resource inventory. This only checks public
    identity, native epoch, physical media and paused/quiescent state. In
    particular, an ``after`` observation alone is not proof the job committed.
    """
    from .application_version_origin import NativeApplicationHead
    from .upgrade_contract import ReleaseTransition
    if (not isinstance(transition,ReleaseTransition) or side not in ('before','after')
            or type(quiescent) is not bool):
        raise ValueError('维护态核对需要原版本转换合同和明确的前后阶段。')
    release,epoch=((transition.from_release,transition.from_epoch) if side=='before'
        else (transition.to_release,transition.to_epoch))
    expected=NativeApplicationHead(transition.installation_id,transition.instance_id,
        release,epoch,initialization_fingerprint)
    return _verify_application_native_head(pg,identifier,values,expected,media_root,quiescent=quiescent,
        allow_uninitialized_media=allow_uninitialized_media,require_paused=quiescent or side=='after')


def verify_pending_transition_application_state(pg,identifier,values,transition,media_root,
        initialization_fingerprint,*,allow_uninitialized_media=False):
    """Require an exact, quiescent known side before running a readonly probe.

    The returned head describes current identity only, never commit status.
    Select one of the two closed sides and then re-read all shared invariants;
    do not catch an arbitrary failed 'after' check and fall back to 'before'.
    """
    from .application_version_origin import NativeApplicationHead
    from .upgrade_contract import ReleaseTransition
    if not isinstance(transition,ReleaseTransition):raise ValueError('待核对观察需要原封闭转换合同。')
    sample=_application_snapshot(pg,identifier,values,native=True)
    if not isinstance(sample,dict):raise InstallConflict('待核对数据库响应不是明确的身份对象。')
    native=sample.get('native')
    if (not isinstance(native,dict) or type(native.get('epoch')) is not int
            or (native.get('release_digest'),native['epoch']) not in (
                (transition.from_release,transition.from_epoch),(transition.to_release,transition.to_epoch))
            or native!={'operation_id':transition.installation_id,'instance_id':transition.instance_id,
                'release_digest':native['release_digest'],'epoch':native['epoch']}):
        raise InstallConflict('待核对native身份不是原转换的准确前后状态。')
    expected=NativeApplicationHead(transition.installation_id,transition.instance_id,native['release_digest'],
        native['epoch'],initialization_fingerprint)
    return _verify_application_native_head(pg,identifier,values,expected,media_root,quiescent=True,
        allow_uninitialized_media=allow_uninitialized_media)


def _verify_application_native_head(pg,identifier,values,head,media_root,*,quiescent,allow_uninitialized_media=False,
        require_paused=True):
    """Shared readonly invariants for a published head or an original transition."""
    try:
        if type(allow_uninitialized_media) is not bool or type(require_paused) is not bool:raise ValueError()
        sample=_application_snapshot(pg,identifier,values,native=True,**({'empty_media':True} if allow_uninitialized_media else {}))
        media=_checked_directory(Path(media_root));info=media.stat()
        identity={'operation_id':head.installation_id,'instance_id':head.instance_id,
            'release_digest':head.release_digest}
        expected={'installation':identity,'volume':{'root_path':'/var/lib/conversations/media',
            'device':info.st_dev,'inode':str(info.st_ino),'maintenance_id':None},
            'channels_paused':True if require_paused else sample.get('channels_paused'),
            'no_claimed':True,'native':{**identity,'epoch':head.epoch},
            'initialization_fingerprint':head.initialization_fingerprint,'fence_owned':True,
            'no_writers':True,'no_other_sessions':sample.get('no_other_sessions')}
        unused=False
        if allow_uninitialized_media:
            if type(sample.get('empty_media')) is not bool:raise ValueError()
            expected['empty_media']=sample['empty_media']
            unused=sample.get('volume') is None and sample['empty_media'] and next(media.iterdir(),None) is None
            if unused:expected['volume']=None
        if (sample!=expected or any(sample[key] is not True for key in
                ('no_claimed','fence_owned','no_writers'))
                or type(sample['channels_paused']) is not bool
                or require_paused and sample['channels_paused'] is not True
                or type(sample['native']['epoch']) is not int
                or type(sample['no_other_sessions']) is not bool
                or (quiescent and not sample['no_other_sessions'])):
            raise ValueError()
        after=media.stat()
        if ((info.st_dev,info.st_ino,info.st_mtime_ns,info.st_ctime_ns)!=
                (after.st_dev,after.st_ino,after.st_mtime_ns,after.st_ctime_ns)
                or unused and next(media.iterdir(),None) is not None):raise ValueError()
    except (ValueError,KeyError,TypeError,AttributeError,OSError):
        raise InstallConflict('当前应用发行、原数据库代次、附件目录或暂停状态未核对通过。') from None
    return head
