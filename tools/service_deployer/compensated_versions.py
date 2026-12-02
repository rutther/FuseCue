"""Explicit two-native-transition publication, never a fabricated intermediate head.

Only the Root journal is implemented here. Its trusted caller must separately
prove current recovery authority, both actual native outcomes, current physical
resources and final application health. No public admission/executor is enabled.
"""
from dataclasses import asdict
import hashlib,hmac,json,sqlite3

from .application_versions import ApplicationVersion,_BINDING,_digest,_encode
from .state import InstallConflict
from .upgrade_contract import ReleaseTransition,parse_transition

DOMAIN=b'application-compensated-publication-v1\0'
FIELDS={'schema_version','deployment_id','sequence','generation_id','expected_head',
    'version_fingerprint','unpublished','compensation','committed_receipts','health'}


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS application_version_compensation(
        deployment_id TEXT NOT NULL,sequence INTEGER NOT NULL,generation_id TEXT NOT NULL UNIQUE,
        unpublished_request_id TEXT NOT NULL UNIQUE,document TEXT NOT NULL,authentication TEXT NOT NULL,
        PRIMARY KEY(deployment_id,sequence))''')


def committed_fact(transition,value,*,receipt=False):
    expected={'request_id':transition.request_id,'installation_id':transition.installation_id,
        'instance_id':transition.instance_id,'release_digest':transition.to_release,
        'epoch':transition.to_epoch,'fingerprint':hashlib.sha256(transition.document()).hexdigest()}
    if (not isinstance(value,dict) or set(value)!=set(expected)|({'replayed'} if receipt else set())
            or type(value['epoch']) is not int or any(value[key]!=item for key,item in expected.items())
            or receipt and type(value['replayed']) is not bool):
        raise InstallConflict('补偿发布需要两个精确原转换的已提交回执。')
    return expected


def records(versions,db,deployment):
    # Readonly older controllers have no table. A compensated version cannot
    # silently fall back: the normal one-transition link rejects it below.
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='application_version_compensation'").fetchone() is None:
        return {}
    rows=db.execute('SELECT * FROM application_version_compensation WHERE deployment_id=? ORDER BY sequence',
        [deployment]).fetchall()
    if len(rows)>256:raise InstallConflict('补偿发布历史超过有界范围。')
    result={}
    for raw in rows:
        document=raw['document']
        if (not isinstance(document,str) or len(document.encode())>65536
                or not hmac.compare_digest(raw['authentication'],versions._mac(DOMAIN,document.encode()))):
            raise InstallConflict('补偿发布来源无法认证。')
        value=json.loads(document)
        if (not isinstance(value,dict) or set(value)!=FIELDS or _encode(value).decode()!=document
                or type(value['schema_version']) is not int or value['schema_version']!=1
                or type(value['sequence']) is not int or value['sequence']<1
                or (value['deployment_id'],value['sequence'],value['generation_id'])
                    !=(deployment,raw['sequence'],raw['generation_id'])
                or not _digest(value['expected_head']) or not _digest(value['version_fingerprint'])
                or not isinstance(value['committed_receipts'],list) or len(value['committed_receipts'])!=2):
            raise InstallConflict('补偿发布来源字段或原指针无效。')
        original=parse_transition(_encode(value['unpublished']))
        compensation=parse_transition(_encode(value['compensation']))
        if (original.request_id!=raw['unpublished_request_id'] or compensation.request_id!=value['generation_id']
                or value['generation_id'] in result):raise InstallConflict('补偿发布与原未发布转换身份不符。')
        for transition,fact in zip((original,compensation),value['committed_receipts']):committed_fact(transition,fact)
        result[value['generation_id']]=value
    return result


def verify_link(versions,previous,current,transition,bridge,transitions):
    original=parse_transition(_encode(bridge['unpublished']))
    reverse=parse_transition(_encode(bridge['compensation']))
    if (reverse!=transition or original.request_id in transitions
            or original.request_id in (previous.application_request_id,previous.generation_id)
            or original.request_id==reverse.request_id
            or bridge['version_fingerprint']!=versions._fingerprint(current)
            or (bridge['deployment_id'],bridge['sequence'],bridge['generation_id'],bridge['expected_head'])
                !=(current.deployment_id,current.sequence,current.generation_id,current.previous_hash)
            or any(getattr(current,key)!=getattr(previous,key) for key in _BINDING)
            or current.sequence!=previous.sequence+1 or current.root_epoch<=previous.root_epoch
            or current.generation_id!=reverse.request_id
            or current.transition_hash!=hashlib.sha256(reverse.document()).hexdigest()
            or current.container_id==previous.container_id or current.image_id!=previous.image_id
            or current.release_digest!=previous.release_digest or current.pg_epoch!=previous.pg_epoch+2
            or (original.installation_id,original.instance_id,original.from_release,original.from_epoch)
                !=(previous.installation_id,previous.business_instance_id,previous.release_digest,previous.pg_epoch)
            or (reverse.installation_id,reverse.instance_id,reverse.from_release,reverse.to_release,
                reverse.from_epoch,reverse.to_epoch,reverse.schema_hash)
                !=(previous.installation_id,previous.business_instance_id,original.to_release,previous.release_digest,
                    original.to_epoch,current.pg_epoch,original.schema_hash)
            or reverse.mode!=('rollback' if original.mode=='upgrade' else 'upgrade')
            or reverse.reverts!=(original.request_id if original.mode=='upgrade' else None)
            or bridge['health']!={'status':'ready','instance_id':current.business_instance_id,
                'release_digest':current.release_digest}):
        raise InstallConflict('补偿发布未绑定原未发布转换、连续代次或原已知健康版本。')
    versions._rollback(original,transitions)
    versions._rollback(reverse,{**transitions,original.request_id:original})
    return original


def append(versions,version,original,compensation,original_receipt,compensation_receipt,health,
        *,expected_head,permit,validate):
    versions._authority(permit,validate)
    if (not isinstance(version,ApplicationVersion) or not isinstance(original,ReleaseTransition)
            or not isinstance(compensation,ReleaseTransition) or not _digest(expected_head)
            or version.previous_hash!=expected_head):
        raise ValueError('补偿发布需要两个封闭转换及原指针互斥授权。')
    bridge={'schema_version':1,'deployment_id':version.deployment_id,'sequence':version.sequence,
        'generation_id':version.generation_id,'expected_head':expected_head,
        'version_fingerprint':versions._fingerprint(version),'unpublished':asdict(original),
        'compensation':asdict(compensation),'committed_receipts':[
            committed_fact(original,original_receipt,receipt=True),
            committed_fact(compensation,compensation_receipt,receipt=True)],'health':health}
    document=_encode(bridge).decode()
    if len(document.encode())>65536:raise ValueError('补偿发布凭据超过有界范围。')
    try:
        with versions.store._write() as db:
            permit.check(versions.store);validate(db,version)
            history,transitions=versions._history(db,version.deployment_id)
            if not history:raise InstallConflict('原应用版本尚未登记。')
            previous=history[-1]
            if previous['version']['generation_id']==version.generation_id:
                if (previous['version']!=asdict(version) or transitions.get(compensation.request_id)!=compensation
                        or records(versions,db,version.deployment_id).get(version.generation_id)!=bridge):
                    raise InstallConflict('同一补偿发布不能采用不同来源或结果。')
                return previous
            if previous['fingerprint']!=expected_head:raise InstallConflict('原应用已被另一发布推进，旧补偿不能覆盖。')
            verify_link(versions,ApplicationVersion(**previous['version']),version,compensation,bridge,transitions)
            result=versions._insert(db,version,compensation)
            db.execute('INSERT INTO application_version_compensation VALUES(?,?,?,?,?,?)',[
                version.deployment_id,version.sequence,version.generation_id,original.request_id,
                document,versions._mac(DOMAIN,document.encode())])
            versions._advance_head(db,version,result,expected_head)
            return result
    except sqlite3.Error:
        raise InstallConflict('补偿发布未完整持久化；原指针及补偿记录保持。') from None
