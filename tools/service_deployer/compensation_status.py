"""Bounded readonly management state; observations/maintenance run in workers."""
import time

from .application_upgrades import ApplicationUpgradeRequests
from .backup_requests import BackupRequests, _identity
from .upgrade_catalog import parse_approval
from .upgrade_compensation_state import ADMISSION


class CompensationStatus:
    def __init__(self,queue,*,ready=False,cleanup_ready=False):
        if not isinstance(queue,ApplicationUpgradeRequests) or type(ready) is not bool or type(cleanup_ready) is not bool:
            raise ValueError('补偿管理需要明确的同源队列和私有执行能力。')
        self.queue,self.operations,self.cleanup=queue,queue.compensations,queue.compensation_cleanup
        self.ready,self.cleanup_ready=ready,cleanup_ready

    def read(self,original_id,deployment_id,*,actor_digest,session_digest):
        BackupRequests._bindings(actor_digest,session_digest);_identity(original_id)
        q,o,c=self.queue,self.operations,self.cleanup
        result={'original_id':original_id,'deployment_id':deployment_id,'operation':None,'grant':None,
            'publication':None,'cleanup':None,'pending':False,'expected_epoch':None,
            'can_propose':False,'can_authorize':False,'can_cleanup':False,'reason':'not_applicable'}
        with q.store._write() as db:
            parent,head,version=o.recoveries._parent(db,original_id,deployment_id,actor_digest,session_digest)
            found=db.execute('SELECT id FROM upgrade_compensation_operation WHERE original_id=?',[original_id]).fetchone()
            plan=o._plan(db,found['id']) if found else None
            if plan is None:
                if not self.ready:
                    result['reason']='executor_unavailable'
                    return result
                try:
                    checked,source,_,_=o.recoveries._state(db,original_id,deployment_id,actor_digest,session_digest)
                    o._material(db,checked)
                    approval=parse_approval(checked['approval_doc'])
                    q.catalog.approve(approval.to_release,approval.to_image,source.release_digest,
                        mode='rollback' if checked['mode']=='upgrade' else 'upgrade')
                    if q.authority is not None:
                        q.authority.require_intent(db,source,actor_digest,session_digest,action='compensate',
                            target_release=checked['target_release'],original_id=original_id)
                    result.update(can_propose=True,expected_epoch=checked['epoch'],reason='proposal_available')
                except PermissionError:
                    result['reason']='authorization_required'
                except ValueError:
                    result['reason']='original_inspection_required'
                return result
            if plan['deployment_id']!=deployment_id:
                raise ValueError('补偿记录不属于此部署。')
            result['operation']=o._public(plan)
            grant_ids=[row[0] for row in db.execute('SELECT id FROM upgrade_compensation_grant WHERE operation_id=? ORDER BY rowid',[plan['id']])]
            if len(grant_ids)>64:raise ValueError('原补偿授权超过有界范围。')
            grants=[o._grant(db,identity) for identity in grant_ids]
            if grants:
                latest=grants[-1];value=latest['input']
                expired=latest['status']=='queued' and time.time()>=min(value['expires_at'],value['created_at']+ADMISSION)
                result['grant']=o._grant_public(latest)|{'maintenance_epoch':value['maintenance_epoch'],
                    'admission_expired':expired}
                result['pending']=latest['status']=='running' or latest['status']=='queued' and not expired
            if plan['state']=='published':
                pub=c.records.publication(db,plan['id'])
                pending=c.records.completed(db,pub) is None
                current=head['fingerprint']==pub['published_head']
                from .compensation_business_steps import CompensationBusinessRecords
                business_pending=not CompensationBusinessRecords(q).ready(db,pub)
                result['publication']={'release_digest':pub['version']['release_digest'],
                    'head_fingerprint':pub['published_head'],'maintenance_pending':pending,'is_current':current}
                c.records.chain(db,pub)
                ids=[row[0] for row in db.execute('SELECT id FROM upgrade_compensation_cleanup_request WHERE operation_id=? ORDER BY rowid',[plan['id']])]
                if len(ids)>64:raise ValueError('原补偿收尾超过有界范围。')
                cleanups=[c.records.request(db,identity) for identity in ids]
                if cleanups:
                    latest=cleanups[-1];value=latest['input']
                    expired=latest['status']=='queued' and time.time()>=min(value['expires_at'],value['created_at']+ADMISSION)
                    result['cleanup']=c._public(latest)|{'maintenance_epoch':value['maintenance_epoch'],'admission_expired':expired}
                    result['pending']=latest['status']=='running' or latest['status']=='queued' and not expired
                result['reason']=('historical_publication' if not current else
                    'business_restore_pending' if pending and business_pending else 'cleanup_pending' if pending else 'published')
                if current and pending and not result['pending'] and not self.cleanup_ready:
                    result['reason']='cleanup_executor_unavailable'
                if current and pending and not result['pending'] and self.cleanup_ready:
                    try:
                        _,root,_=c._state(db,pub,actor_digest,session_digest)
                        result.update(can_cleanup=True,expected_epoch=root['epoch'])
                    except PermissionError:
                        result['reason']='authorization_required'
                    except ValueError:
                        result['reason']='original_inspection_required'
                return result
            if result['pending']:
                result['reason']=result['grant']['status']
                return result
            if not self.ready:
                result['reason']='executor_unavailable'
                return result
            try:
                checked,source,root,_=o._state(db,plan,actor_digest,session_digest)
                if q.authority is not None:
                    q.authority.require_intent(db,source,actor_digest,session_digest,action='compensate',
                        target_release=checked['target_release'],original_id=original_id)
                result.update(can_authorize=True,expected_epoch=root['epoch'],reason='authorization_available')
            except PermissionError:
                result['reason']='authorization_required'
            except ValueError:
                result['reason']='original_inspection_required'
            return result
