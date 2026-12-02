"""Nonsecret resource intents fenced by the original running restore epoch."""
import hashlib
import hmac
import json
import re
import time

from .backup_requests import _encoded, _identity
from .state import InstallConflict


def existing_resource_paths(binding,target,owner_id,profile,records,*,coordinator=None):
    """Validate original immutable intents and existing paths, without adoption.

    The caller authenticates ``records`` with read_existing and validates the
    approved target. Historical release/image contracts stay historical when a
    current application advances; this function never creates directories.
    """
    from pathlib import Path
    from .restore_contract import RestoreBinding
    from .execution_resources import directory_identity
    from .storage import _checked_directory
    if (not isinstance(binding,RestoreBinding) or not isinstance(target,dict)
            or target.get('deployment_id')!=binding.deployment_id
            or not isinstance(owner_id,str) or not re.fullmatch('[a-f0-9]{64}',owner_id)
            or not isinstance(profile,dict) or not isinstance(records,dict)):
        raise ValueError('原恢复资源需要明确的原业务、目标和归属。')
    identity=binding.restore_request_id
    suffix=hashlib.sha256(binding.deployment_id.encode()).hexdigest()[:24]
    pgname='siteos-cv-pg-'+suffix;networkname='siteos-conversations-'+suffix
    jobname=lambda action:'siteos-cv-job-'+hashlib.sha256((identity+':'+action).encode()).hexdigest()[:24]
    directories={'authentication':('temporary','authenticate-'+identity.replace('-','')[:24]),
        'media':('media','data'),'temporary':('temporary','runtime'),'recovery':('temporary','recovery'),
        'service-control':('control','service'),'postgres':('database',pgname)}
    common={'business_instance_id':binding.business_instance_id,'deployment_id':binding.deployment_id,
        'release_digest':binding.release_digest}
    expected={key:{'kind':'directory','contract':{**common,'root':role,'relative':relative}}
        for key,(role,relative) in directories.items()}
    expected[networkname]={'kind':'network','contract':{**common,'name':networkname,'owner_id':owner_id}}
    try:
        for role,name,image in (('postgres',pgname,profile['postgres_image']),
                ('provision',jobname('provision'),profile['service_image']),('restore',jobname('restore'),profile['service_image'])):
            if not isinstance(image,str) or not re.fullmatch('sha256:[a-f0-9]{64}',image):raise ValueError()
            expected[name]={'kind':'container','contract':{**common,'role':role,'name':name,'image':image,'owner_id':owner_id}}
        if set(records)!=set(expected):raise ValueError()
        for key,row in expected.items():
            actual=records[key]
            if (not isinstance(actual,dict) or set(actual)!={'kind','contract','observed'}
                    or actual['kind']!=row['kind'] or actual['contract']!=row['contract']
                    or actual['observed'] is None):raise ValueError()
            RestoreResources._observation(actual['kind'],actual['observed'])
        paths={}
        for key,(role,relative) in directories.items():
            path=_checked_directory(Path(target['roots'][role]['path'])/relative)
            from .storage_reattachment_state import historical_identity_matches
            if not historical_identity_matches(coordinator,owner_kind='restore',owner_id=identity,
                    contract_hash=hashlib.sha256(_encoded(records[key]['contract'])).hexdigest(),
                    role=key,target=role,path=str(path),deployment_id=binding.deployment_id,
                    historical=records[key]['observed'],actual=directory_identity(path)):
                raise ValueError()
            paths[key]=path
        return paths
    except (ValueError,TypeError,KeyError,OSError):
        raise InstallConflict('原恢复资源意图、目录或实际ID已变化，未创建替代资源。') from None


class RestoreResources:
    def __init__(self, requests, request_id, *, permit, resource_epoch=None):
        self.requests, self.store = requests, requests.store
        self.coordinator, self.permit, self.request_id = requests.coordinator, permit, _identity(request_id)
        permit.check(self.store)
        with self.store._write() as db:
            self.row = requests._authenticated(db.execute('SELECT * FROM restore_request WHERE id=?', [request_id]).fetchone())
            claim = db.execute('SELECT * FROM maintenance_operation WHERE id=?', [request_id]).fetchone()
            if claim is None or claim['kind'] != 'restore' or claim['state'] != 'running' or not claim['token_hash']:
                raise InstallConflict('恢复资源没有有效的原执行代次。')
            self.epoch, self.claim_hash = claim['epoch'], claim['token_hash']
            self.resource_epoch=self.epoch if resource_epoch is None else resource_epoch
            if type(self.resource_epoch) is not int or not 1<=self.resource_epoch<=self.epoch:
                raise InstallConflict('原恢复资源代次无效。')
            db.execute('''CREATE TABLE IF NOT EXISTS restore_resource(
                request_id TEXT NOT NULL,epoch INTEGER NOT NULL,resource_key TEXT NOT NULL,
                kind TEXT NOT NULL,contract TEXT NOT NULL,fingerprint TEXT NOT NULL,observed TEXT,
                created_at REAL NOT NULL,PRIMARY KEY(request_id,epoch,resource_key))''')
        self.source, self.target = json.loads(self.row['source_doc']), json.loads(self.row['target_doc'])
        self.suffix = hashlib.sha256(self.target['deployment_id'].encode()).hexdigest()[:24]

    @staticmethod
    def read_existing(requests,request_id,epoch):
        """Read original immutable intents; does not adopt or execute resources."""
        identity=_identity(request_id)
        if type(epoch) is not int or epoch<1:raise ValueError('原恢复资源代次无效。')
        with requests.store._write() as db:
            original=requests._authenticated(db.execute('SELECT * FROM restore_request WHERE id=?',[identity]).fetchone())
            rows=db.execute('SELECT * FROM restore_resource WHERE request_id=? AND epoch=? LIMIT 129',[identity,epoch]).fetchall()
        if not rows or len(rows)>128:raise InstallConflict('原恢复资源记录缺失或超出范围。')
        result={}
        for row in rows:
            fingerprint=hmac.digest(requests.coordinator.key,_encoded({'input_hash':original['input_hash'],
                'epoch':epoch,'kind':row['kind'],'key':row['resource_key'],'contract':row['contract']}),'sha256').hex()
            if not hmac.compare_digest(fingerprint,row['fingerprint']):
                raise InstallConflict('原恢复资源合同无法核验。')
            observed=json.loads(row['observed']) if row['observed'] is not None else None
            if observed is not None:RestoreResources._observation(row['kind'],observed)
            result[row['resource_key']]={'kind':row['kind'],'contract':json.loads(row['contract']),'observed':observed}
        return result

    @staticmethod
    def _observation(kind,value):
        if not isinstance(value,dict):raise ValueError('原恢复资源实际身份无效。')
        if kind in ('container','network'):
            valid=set(value)=={'id'} and isinstance(value['id'],str) and re.fullmatch('[a-f0-9]{64}',value['id'])
        elif kind=='directory':
            valid=(set(value)=={'device','inode','mount_id'} and type(value['device']) is int
                and type(value['inode']) is int and value['device']>=0 and value['inode']>0
                and isinstance(value['mount_id'],str) and len(value['mount_id'])<=128)
        else:valid=False
        if not valid:raise ValueError('恢复资源的实际身份无效。')

    def _current(self, db):
        self.permit.check(self.store)
        row = self.requests._authenticated(db.execute('SELECT * FROM restore_request WHERE id=?', [self.request_id]).fetchone())
        claim = db.execute('SELECT * FROM maintenance_operation WHERE id=?', [self.request_id]).fetchone()
        if (row['input_hash'] != self.row['input_hash'] or claim is None or claim['kind'] != 'restore'
                or claim['state'] != 'running' or claim['epoch'] != self.epoch
                or not hmac.compare_digest(claim['token_hash'] or '', self.claim_hash)):
            raise InstallConflict('原恢复资源执行身份已失效。')

    def current(self):
        with self.store._write() as db:
            self._current(db)

    def job_name(self, action):
        if action not in ('provision', 'restore'):
            raise ValueError('未批准的恢复子任务。')
        return 'siteos-cv-job-' + hashlib.sha256((self.request_id + ':' + action).encode()).hexdigest()[:24]

    def intent(self, kind, key, spec):
        if not isinstance(spec, dict):
            raise ValueError('恢复资源合同无效。')
        if kind == 'directory':
            approved = {'authentication': ('temporary', 'authenticate-' + self.request_id.replace('-', '')[:24]),
                        'media': ('media', 'data'), 'temporary': ('temporary', 'runtime'),
                        'recovery': ('temporary', 'recovery'), 'service-control': ('control', 'service'),
                        'postgres': ('database', 'siteos-cv-pg-' + self.suffix)}
            if key not in approved or spec != dict(zip(('root', 'relative'), approved[key])):
                raise ValueError('恢复目录不属于批准的原目标用途。')
        elif kind == 'network':
            if (set(spec) != {'name', 'owner_id'} or key != 'siteos-conversations-' + self.suffix
                    or spec['name'] != key or not isinstance(spec['owner_id'], str)
                    or not re.fullmatch('[a-f0-9]{64}', spec['owner_id'])):
                raise ValueError('恢复网络合同无效。')
        elif kind == 'container':
            if (set(spec) != {'role', 'name', 'image', 'owner_id'} or spec['name'] != key
                    or not isinstance(spec['image'], str) or not re.fullmatch('sha256:[a-f0-9]{64}', spec['image'])
                    or not isinstance(spec['owner_id'], str) or not re.fullmatch('[a-f0-9]{64}', spec['owner_id'])):
                raise ValueError('恢复容器合同包含未知或敏感字段。')
            role = spec['role']
            expected = ('siteos-cv-pg-' + self.suffix if role == 'postgres' else
                        self.job_name(role) if role in ('provision', 'restore') else None)
            if expected != key:
                raise ValueError('恢复容器不属于原请求或独立槽位。')
        else:
            raise ValueError('未批准的恢复资源类型。')
        body = _encoded({'business_instance_id': self.source['business_instance_id'],
                         'deployment_id': self.target['deployment_id'], 'release_digest': self.source['release_digest'], **spec}).decode()
        fingerprint = hmac.digest(self.coordinator.key, _encoded({
            'input_hash': self.row['input_hash'], 'epoch': self.resource_epoch, 'kind': kind, 'key': key, 'contract': body}), 'sha256').hex()
        with self.store._write() as db:
            self._current(db)
            old = db.execute('SELECT fingerprint FROM restore_resource WHERE request_id=? AND epoch=? AND resource_key=?',
                             [self.request_id, self.resource_epoch, key]).fetchone()
            if old is not None and old['fingerprint'] != fingerprint:
                raise InstallConflict('同名恢复资源合同已变化。')
            if old is None:
                if db.execute('SELECT count(*) FROM restore_resource WHERE request_id=?', [self.request_id]).fetchone()[0] >= 128:
                    raise InstallConflict('恢复资源记录超出限制。')
                db.execute('INSERT INTO restore_resource VALUES(?,?,?,?,?,?,NULL,?)',
                           [self.request_id, self.resource_epoch, key, kind, body, fingerprint, time.time()])
        return key

    def observe(self, key, value):
        with self.store._write() as db:
            self._current(db)
            row = db.execute('SELECT kind,contract,fingerprint,observed FROM restore_resource WHERE request_id=? AND epoch=? AND resource_key=?',
                             [self.request_id, self.resource_epoch, key]).fetchone()
            if row is None or not isinstance(value, dict):
                raise InstallConflict('恢复资源必须先记录创建意图。')
            fingerprint = hmac.digest(self.coordinator.key, _encoded({'input_hash': self.row['input_hash'],
                'epoch': self.resource_epoch, 'kind': row['kind'], 'key': key, 'contract': row['contract']}), 'sha256').hex()
            if not hmac.compare_digest(fingerprint, row['fingerprint']):
                raise InstallConflict('原恢复资源创建合同无法验证。')
            self._observation(row['kind'],value)
            document = _encoded(value).decode()
            if row['observed'] not in (None, document):
                raise InstallConflict('原恢复资源实际身份不能被替换。')
            db.execute('UPDATE restore_resource SET observed=? WHERE request_id=? AND epoch=? AND resource_key=?',
                       [document, self.request_id, self.resource_epoch, key])
