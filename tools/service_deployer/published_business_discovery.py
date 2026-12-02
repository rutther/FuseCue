"""Fresh-owner discovery of a published business child's missing CID.

A fixed name yields an untrusted candidate. Full recipe/native/inventory
observation precedes the Root CAS. The creator's authenticated NULL record is
retained unchanged in its original writer audit; no old job is started here.
"""
import hashlib
import hmac
import json
import re

from .application_upgrades import authenticated_upgrade_step
from .application_versions import _digest
from .backup_requests import _encoded
from .docker_control import DockerControl
from .published_business_steps import business_step,published_business_records
from .state import InstallConflict

TABLE='application_upgrade_business_discovery'
FIELDS={'upgrade_id','upgrade_hash','step','previous','observed','creator_id','writer_id','writer_hash','head','state'}


def find_business_job(name):
    if not isinstance(name,str) or re.fullmatch('siteos-cv-job-[a-f0-9]{24}',name) is None:
        raise ValueError('业务候选必须来自原固定子任务名。')
    row=DockerControl()._inspect(name)
    if row is None:return None
    if not _digest(row.get('Id')):raise InstallConflict('原业务候选缺少明确CID。')
    return row['Id']


def discovery_record(queue,db,parent,name,previous,observed):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",[TABLE]).fetchone():
        raise InstallConflict('业务CID变化没有独立发现审计。')
    raw=db.execute('SELECT document,authentication FROM '+TABLE+' WHERE upgrade_id=? AND step=?',[parent['id'],name]).fetchone()
    if (raw is None or not hmac.compare_digest(raw['authentication'],queue._mac(
            b'published-business-discovery-v1\0',{'document':raw['document']}))):
        raise InstallConflict('业务CID发现审计无法认证。')
    try:
        value=json.loads(raw['document']);kind=business_step(name)
        expected={**previous,'container_id':observed['container_id'],'observation_hash':observed['observation_hash']}
        if (set(value)!=FIELDS or kind is None or value['upgrade_id']!=parent['id']
                or value['upgrade_hash']!=parent['input_hash'] or value['step']!=name
                or value['previous']!=previous or value['observed']!=observed or expected!=observed
                or previous['container_id'] is not None or previous['result'] is not None
                or value['creator_id']!=kind[1] or value['writer_id']==kind[1]
                or value['state'] not in ('created','exited') or not _digest(observed['container_id'])):
            raise ValueError()
        from .published_upgrade_cleanup import PublishedUpgradeCleanupRequests
        reader=object.__new__(PublishedUpgradeCleanupRequests);reader.queue=queue;reader.store=queue.store
        writer=reader._row(db,value['writer_id'])
        if (writer['input_hash']!=value['writer_hash'] or writer['upgrade_hash']!=parent['input_hash']
                or writer['upgrade_id']!=parent['id'] or writer['expected_head']!=value['head']):raise ValueError()
    except (ValueError,KeyError,TypeError):raise InstallConflict('业务CID发现不是同一原NULL事实与独立新写入者。') from None
    return value


class PublishedBusinessDiscovery:
    def __init__(self,queue,inspector):
        from .restored_upgrade_inspector import RestoredDeploymentInspector
        if not isinstance(inspector,RestoredDeploymentInspector) or inspector.coordinator is not queue.coordinator:
            raise ValueError('业务资源发现需要同一完整物理检查器。')
        self.queue,self.inspector=queue,inspector

    def confirm(self,execution):
        from .published_upgrade_cleanup import PublishedCleanupExecution
        from .restored_upgrade_inspector import RestoredResourceObservation
        q=self.queue
        if not isinstance(execution,PublishedCleanupExecution) or execution.requests.queue is not q:
            raise ValueError('业务资源发现需要当前独立收尾执行权。')
        with q.store._write() as db:
            version=execution._current(db)
            parent=q._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[execution.row['upgrade_id']]).fetchone())
            rows=published_business_records(q,db,parent)
            missing={name:row for name,row in rows.items() if row['container_id'] is None}
            for name in missing:
                creator=execution.requests._row(db,business_step(name)[1])
                if (creator['id']==execution.row['id'] or creator['status']!='needs_recovery'
                        or creator['token_hash'] is not None or creator['epoch']<1):
                    raise InstallConflict('原业务写入者尚未独立结束，不能接管缺失观察。')
        candidates={}
        for name,row in missing.items():
            execution.check();candidate=find_business_job(row['contract']['name'])
            if candidate is not None:candidates[name]=candidate
        if not candidates:return ()
        if len(set(candidates.values()))!=len(candidates):raise InstallConflict('多个原业务意图发现了同一CID。')
        proof=self.inspector.inspect_business_discovery(version,permit=execution.permit,candidates=candidates)
        if (type(proof) is not RestoredResourceObservation or proof.head_fingerprint!=execution.row['expected_head']
                or proof.components.version!=version):raise InstallConflict('业务资源发现没有绑定当前完整现场。')
        states={row.container_id:row for row in proof.inventory.containers}
        if any(identity not in states or states[identity].status not in ('created','exited')
                or states[identity].running is not False for identity in candidates.values()):
            raise InstallConflict('原业务子任务仍运行或状态未知，未登记或重放。')
        with q.store._write() as db:
            if execution._current(db)!=version:raise InstallConflict('发现期间原发布版本已变化。')
            current=q._authenticated(db.execute('SELECT * FROM application_upgrade_request WHERE id=?',[parent['id']]).fetchone())
            if current!=parent or published_business_records(q,db,current)!=rows:
                raise InstallConflict('发现期间原业务意图或NULL观察已变化。')
            for name,identity in candidates.items():
                previous=missing[name]
                old=authenticated_upgrade_step(q,db,parent,'old_application')
                if identity in (version.container_id,old['contract']['container_id']) or db.execute(
                        'SELECT 1 FROM application_upgrade_step WHERE request_id=? AND container_id=?',[parent['id'],identity]).fetchone():
                    raise InstallConflict('原业务候选与已知资源重复。')
                auth=q._mac(b'application-upgrade-observation-v1\0',{'contract_hash':previous['contract_hash'],'container_id':identity})
                db.execute('UPDATE application_upgrade_step SET container_id=?,observation_hash=? WHERE request_id=? AND step=?',[
                    identity,auth,parent['id'],name])
                observed=authenticated_upgrade_step(q,db,parent,name)
                value={'upgrade_id':parent['id'],'upgrade_hash':parent['input_hash'],'step':name,
                    'previous':previous,'observed':observed,'creator_id':business_step(name)[1],
                    'writer_id':execution.row['id'],'writer_hash':execution.row['input_hash'],
                    'head':execution.row['expected_head'],'state':states[identity].status}
                document=_encoded(value).decode()
                if len(document.encode())>131072:raise InstallConflict('业务发现审计超过有界控制预算。')
                db.execute('INSERT INTO '+TABLE+' VALUES(?,?,?,?)',[parent['id'],name,document,
                    q._mac(b'published-business-discovery-v1\0',{'document':document})])
        self.inspector.inspect(version,permit=execution.permit)
        execution.check()
        return tuple(sorted(candidates))
