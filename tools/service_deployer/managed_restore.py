"""Managed empty-target restoration through signed fixed container commands.

No business app or channel worker is started. Errors retain the original run,
resource identities, private staging and shared hold for explicit inspection.
"""
import base64
import dataclasses
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import time

from .backup_requests import _encoded, _identity
from .docker_network import DockerNetwork
from .docker_pg import DockerPostgres
from .docker_service import DockerService
from .execution_resources import directory_identity
from .network_policy import service_environment as network_environment
from .postgres_credentials import postgres_credentials
from .release import PG_BACKUP_CLIENT_CAPABILITY
from .restore_capacity import RestoreCapacity, validate_restore_budget
from .restore_job import RestoreJob
from .restore_preparation import authenticate_restore
from .restore_requests import RestoreRequests
from .restore_resources import RestoreResources
from .secrets_store import DeploymentSecrets
from .state import InstallConflict


class ManagedRestoreAdapter:
    def __init__(self, coordinator, sources, targets, profiles, policy):
        self.coordinator, self.store, self.sources, self.targets = coordinator, coordinator.store, sources, targets
        self.profiles = json.loads(json.dumps(profiles, allow_nan=False))
        self.max_bytes = sources.max_bytes
        self.policy = validate_restore_budget(policy, self.max_bytes)
        ledger = coordinator.capacity
        self.binding_digest = self._hash({'profiles': self.profiles, 'policy': self.policy,
            'backup_adapter': sources.binding_digest,
            'capacity': None if ledger is None else {'root': str(ledger.root), 'host_id': ledger.host_id,
                                                    'headroom_bytes': ledger.headroom_bytes}})
        with self.store._write() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS restore_run(
                request_id TEXT PRIMARY KEY,epoch INTEGER NOT NULL,request_digest TEXT NOT NULL,
                state TEXT NOT NULL,result_doc TEXT,result_hash TEXT,updated_at REAL NOT NULL)''')
            if 'resource_epoch' not in {r['name'] for r in db.execute('PRAGMA table_info(restore_run)')}:
                db.execute('ALTER TABLE restore_run ADD COLUMN resource_epoch INTEGER')
            db.execute('UPDATE restore_run SET resource_epoch=epoch WHERE resource_epoch IS NULL')

    def _hash(self, document):
        return hmac.digest(self.coordinator.key, b'managed-restore-v1\0' + _encoded(document), 'sha256').hex()

    def supported(self, source, target):
        profile = self.profiles.get(target.get('database_connection'), {})
        release = self.coordinator.releases.get(source.get('release_digest'))
        return (self.coordinator.capacity is not None
            and not self.coordinator.capacity.summary().get('reconciliation_required')
            and release is not None and PG_BACKUP_CLIENT_CAPABILITY in release.capabilities
            and profile.get('kind') == 'managed' and isinstance(profile.get('image_contract'), dict)
            and set(profile['image_contract']) == {'bundle_digest','recipe_digest'}
            and all(isinstance(profile.get(key), str) and re.fullmatch('sha256:[a-f0-9]{64}', profile[key])
                    for key in ('service_image','postgres_image')))

    @staticmethod
    def _require_root():
        if os.name != 'posix' or os.geteuid() != 0:
            raise InstallConflict('实际受管恢复要求原Linux部署管理员执行身份。')

    def _run_digest(self, row):
        return self._hash({'input_hash': row['input_hash'], 'adapter': row['adapter_hash']})

    def _set_state(self, context, state, result=None):
        context.current()
        document = _encoded(result).decode() if result is not None else None
        with self.store._write() as db:
            context._current(db)
            row = db.execute('SELECT * FROM restore_run WHERE request_id=?', [context.request_id]).fetchone()
            if row is None or row['epoch'] != context.epoch or row['request_digest'] != self._run_digest(context.row):
                raise InstallConflict('原恢复执行记录的代次或合同已变化。')
            db.execute('UPDATE restore_run SET state=?,result_doc=COALESCE(?,result_doc),result_hash=COALESCE(?,result_hash),updated_at=? WHERE request_id=?',
                [state, document, self._hash({'request_digest':row['request_digest'],'result_doc':document}) if document else None,
                 time.time(),context.request_id])

    def inspect(self, request_id):
        identity = _identity(request_id)
        control = RestoreRequests(self.coordinator, self.sources, self.targets, self)
        with self.store._write() as db:
            original = control._authenticated(db.execute('SELECT * FROM restore_request WHERE id=?', [identity]).fetchone())
            row = db.execute('SELECT * FROM restore_run WHERE request_id=?', [identity]).fetchone()
        if row is None: return {'request_id':identity,'state':'not_started','has_verified_result':False}
        if row['request_digest'] != self._run_digest(original):
            raise InstallConflict('原恢复执行关联无法核验。')
        verified = row['result_doc'] is not None
        if verified and not hmac.compare_digest(self._hash({'request_digest':row['request_digest'],
                'result_doc':row['result_doc']}), row['result_hash'] or ''):
            raise InstallConflict('原恢复执行完成凭据无法核验。')
        return {'request_id':identity,'state':row['state'],'epoch':row['epoch'],'has_verified_result':verified}

    def verified_result(self,request_id,*,permit):
        """Read the original signed completion, without repeating any work.

        This establishes a historical restore receipt only. Activation must
        separately inspect the current target, keys, data and sending owner.
        Unknown/partial children and an outstanding capacity hold are refused.
        """
        permit.check(self.store);identity=_identity(request_id)
        control=RestoreRequests(self.coordinator,self.sources,self.targets,self)
        with self.store._write() as db:
            original=control._authenticated(db.execute('SELECT * FROM restore_request WHERE id=?',[identity]).fetchone())
            row=db.execute('SELECT * FROM restore_run WHERE request_id=?',[identity]).fetchone()
        if (original['adapter_hash']!=self.binding_digest or row is None or row['state']!='verified'
                or row['request_digest']!=self._run_digest(original) or row['result_doc'] is None
                or not hmac.compare_digest(self._hash({'request_digest':row['request_digest'],
                    'result_doc':row['result_doc']}),row['result_hash'] or '')):
            raise InstallConflict('原恢复尚无可查回的认证完成凭据，未重跑子任务。')
        target=json.loads(original['target_doc'])
        if (self.coordinator.capacity is None or not self.coordinator.capacity.completed(
                identity,target['deployment_id'],epoch=row['epoch'])):
            raise InstallConflict('原恢复容量尚未核对完成，不能补记为待激活。')
        permit.check(self.store)
        return control._checked_result(original,json.loads(row['result_doc']))

    def _created_restore(self,request_id,*,permit,running=False):
        from .restore_continuation import created_restore
        return created_restore(self,request_id,permit=permit,running=running)

    def _finished_restore(self,request_id,*,permit,running=False):
        from .restore_continuation import finished_restore
        return finished_restore(self,request_id,permit=permit,running=running)

    def recover_finished(self,request_id,*,permit,on_ready):
        """Read actual completed child/journal/data, never start/repeat restore."""
        self._require_root();permit.check(self.store)
        before=self._finished_restore(request_id,permit=permit)
        on_ready();after=self._finished_restore(request_id,permit=permit,running=True)
        if any(getattr(before,key)!=getattr(after,key) for key in (
                'identity','resource_epoch','run_epoch','binding','environment','receipt','container_present')):
            raise InstallConflict('原已完成子任务在核对期间发生变化，未接管。')
        control=RestoreRequests(self.coordinator,self.sources,self.targets,self)
        context=RestoreResources(control,request_id,permit=permit,resource_epoch=after.resource_epoch)
        result={'binding':after.binding,'operation':after.receipt};control._checked_result(context.row,result)
        try:
            if after.container_present:after.job.remove_finished(after.identity)
            document=_encoded(result).decode()
            with self.store._write() as db:
                context._current(db)
                changed=db.execute('''UPDATE restore_run SET state='verified',result_doc=?,result_hash=?,updated_at=?
                    WHERE request_id=? AND epoch=? AND resource_epoch=? AND request_digest=?''',
                    [document,self._hash({'request_digest':self._run_digest(context.row),'result_doc':document}),time.time(),
                     request_id,after.run_epoch,after.resource_epoch,self._run_digest(context.row)]).rowcount
                if changed!=1:raise InstallConflict('原恢复执行凭据已变化，未补记。')
            RestoreCapacity(self.coordinator,self.max_bytes,self.policy).complete_verified(context,after.run_epoch)
            return result
        except Exception:
            with self.store._write() as db:
                context._current(db)
                db.execute("UPDATE restore_run SET state='inspect_required' WHERE request_id=? AND epoch=?",
                           [request_id,after.run_epoch])
            raise InstallConflict('原已完成结果尚未全部核对，保留原记录及容量，未重复执行还原。') from None

    def resume_created(self,request_id,*,permit,on_ready):
        """Continue only the exact proved-never-started final restore child."""
        self._require_root();permit.check(self.store)
        before=self._created_restore(request_id,permit=permit)
        return self._resume_created_proven(request_id,permit=permit,on_ready=on_ready,before=before)

    def _resume_created_proven(self,request_id,*,permit,on_ready,before):
        on_ready()
        after=self._created_restore(request_id,permit=permit,running=True)
        if any(getattr(before,key)!=getattr(after,key) for key in ('identity','environment','resource_epoch','run_epoch','binding')):
            raise InstallConflict('原还原子任务在核对期间发生变化，未执行。')
        control=RestoreRequests(self.coordinator,self.sources,self.targets,self)
        context=RestoreResources(control,request_id,permit=permit,resource_epoch=after.resource_epoch)
        with self.store._write() as db:
            context._current(db)
            changed=db.execute("""UPDATE restore_run SET epoch=?,state='restoring',updated_at=? WHERE request_id=?
                AND epoch=? AND resource_epoch=? AND result_doc IS NULL AND state IN ('inspect_required','restoring')""",
                [context.epoch,time.time(),request_id,after.run_epoch,after.resource_epoch]).rowcount
            if changed!=1:raise InstallConflict('原恢复执行记录已变化。')
        try:
            hold=RestoreCapacity(self.coordinator,self.max_bytes,self.policy).reserve(context)
            def gate():context.current();hold.check()
            receipt=after.job.start_existing(after.identity,after.environment,before_start=gate)
            result={'binding':after.binding,'operation':receipt};control._checked_result(context.row,result)
            context.current();after.job.remove_finished(after.identity)
            self._set_state(context,'verified',result);hold.complete()
            return result
        except Exception:
            self._set_state(context,'inspect_required')
            raise InstallConflict('原还原继续结果未确认，保留原资源和容量，未重建或激活业务。') from None

    def reconcile_original(self,request_id,*,permit,on_ready):
        """One authorized user action; only read-only probes may fall back.

        After on_ready claims an execution branch, any failure propagates to
        the queue. No alternative branch is attempted after that boundary.
        """
        self._require_root();permit.check(self.store)
        inspected=self.inspect(request_id)
        if inspected['state']=='verified' and inspected['has_verified_result']:
            try:result=self.verified_result(request_id,permit=permit)
            except (ValueError,OSError):
                # A sealed result may precede completing its original hold.
                # Only full original-child evidence can settle that case.
                pass
            else:
                on_ready()
                if self.verified_result(request_id,permit=permit)!=result:
                    raise InstallConflict('原完成结果在核对期间已变化。')
                return result
        try:created=self._created_restore(request_id,permit=permit)
        except (ValueError,OSError):
            return self.recover_finished(request_id,permit=permit,on_ready=on_ready)
        return self._resume_created_proven(request_id,permit=permit,on_ready=on_ready,before=created)

    def restore(self, source, target, request_id, *, permit):
        self._require_root(); permit.check(self.store)
        control = RestoreRequests(self.coordinator, self.sources, self.targets, self)
        context = RestoreResources(control, request_id, permit=permit)
        if (context.source != source or context.target != target or context.row['adapter_hash'] != self.binding_digest
                or not self.supported(source, target)):
            raise InstallConflict('恢复来源、目标或当前执行策略未核对通过。')
        with self.store._write() as db:
            context._current(db)
            if db.execute('SELECT 1 FROM restore_run WHERE request_id=?', [request_id]).fetchone():
                raise InstallConflict('原恢复可能已开始，只能查回原资源，不能重新创建。')
            db.execute("""INSERT INTO restore_run(request_id,epoch,request_digest,state,result_doc,result_hash,updated_at,resource_epoch)
                VALUES(?,?,?,'capacity_pending',NULL,NULL,?,?)""",
                       [request_id, context.epoch, self._run_digest(context.row), time.time(),context.resource_epoch])
        hold = RestoreCapacity(self.coordinator, self.max_bytes, self.policy).reserve(context)
        try:
            prepared = authenticate_restore(self.sources, context, hold)
            self._set_state(context, 'authenticated')
            result = self._execute(context, prepared, hold)
            control._checked_result(context.row, result)
            self._set_state(context, 'verified', result)
            hold.complete()
            return result
        except Exception:
            self._set_state(context, 'inspect_required')
            raise InstallConflict('受管恢复结果未确认；原资源、密钥材料和容量已保留，未启动业务。') from None

    def _directory(self, context, hold, key, root, relative, *, uid=0):
        context.current(); hold.check()
        context.intent('directory', key, {'root':root,'relative':relative})
        path = Path(context.target['roots'][root]['path']) / relative
        path.mkdir(mode=0o700, exist_ok=False)
        if uid: os.chown(path, uid, uid)
        context.observe(key, directory_identity(path))
        return path

    @staticmethod
    def _references(prepared):
        members = {row['name']:row for row in prepared.manifest['members']}
        seen = set()
        for reference in prepared.manifest['metadata']['volume']['references']:
            if not isinstance(reference,dict) or not isinstance(reference.get('storage_ref'),str):
                raise ValueError('归档附件引用无效。')
            name = 'media/' + reference['storage_ref']; member = members.get(name)
            if (member is None or name in seen or (reference.get('status') == 'ready'
                    and (member['size'],member['sha256']) != (reference.get('size_bytes'),reference.get('sha256')))):
                raise ValueError('原归档附件引用与认证成员不一致。')
            seen.add(name)

    @staticmethod
    def _environments(source,target,profile,owner,values,pg):
        common={**profile['service_environment'],**(network_environment(target['network_policy']) if target.get('network_policy') else {}),
            'CONVERSATIONS_SECRET_KEY':owner['secret_key'],'CONVERSATIONS_HEALTH_TOKEN':owner['health_token'],
            'CONVERSATIONS_INSTANCE_ID':source['business_instance_id'],'CONVERSATIONS_RELEASE_DIGEST':source['release_digest'],
            'CONVERSATIONS_OIDC_SIGNING_KEY_B64':base64.b64encode(owner['oidc_signing_key'].encode()).decode(),
            'CONVERSATIONS_DB_HOST':pg.name,'CONVERSATIONS_DB_PORT':'5432','CONVERSATIONS_DB_NAME':values['database'],
            'CONVERSATIONS_MEDIA_ROOT':'/var/lib/conversations/media','CONVERSATIONS_TEMP_ROOT':'/var/lib/conversations/temporary'}
        return {'runtime':{**common,'CONVERSATIONS_DB_USER':values['runtime'],'CONVERSATIONS_DB_PASSWORD':values['runtime_password']},
                'migration':{**common,'CONVERSATIONS_DB_USER':values['migrator'],'CONVERSATIONS_DB_PASSWORD':values['migrator_password']}}

    def _execute(self, context, prepared, hold):
        self._references(prepared)
        source, target = context.source, context.target
        release = self.coordinator.releases[source['release_digest']]; release.revalidate()
        profile = self.profiles[target['database_connection']]
        vault = DeploymentSecrets(self.store, self.coordinator.key)
        owner = vault.get_or_create('restore:' + context.request_id, lambda: {
            'binding_digest': prepared.binding.digest(), 'owner_id': secrets.token_hex(32),
            'postgres_password': secrets.token_urlsafe(40), 'secret_key': prepared.recovery['secret_key'],
            'oidc_signing_key': prepared.recovery['oidc_key'], 'health_token': prepared.recovery['health_token']})
        if owner.get('binding_digest') != prepared.binding.digest():
            raise InstallConflict('已有恢复凭据不属于原认证来源。')
        marker_key = hmac.digest(self.coordinator.key, ('restore-provision:' + context.request_id + ':' + target['deployment_id']).encode(), 'sha256')
        class ScopedVault:
            key = marker_key
            def get_or_create(self, label, factory): return vault.get_or_create(label, factory)
        values = postgres_credentials(ScopedVault(), 'managed', context.request_id, target['deployment_id'])
        media = self._directory(context, hold, 'media', 'media', 'data', uid=10001)
        temporary = self._directory(context, hold, 'temporary', 'temporary', 'runtime', uid=10001)
        recovery = self._directory(context, hold, 'recovery', 'temporary', 'recovery', uid=10001)
        service_control = self._directory(context, hold, 'service-control', 'control', 'service')
        network = DockerNetwork(instance_id=target['deployment_id'], owner_id=owner['owner_id'])
        context.intent('network', network.name, {'name':network.name,'owner_id':owner['owner_id']})
        binding = network.ensure(); context.observe(network.name, {'id':binding['id']})
        hold.check(); self._set_state(context, 'preparing')
        dbroot = Path(target['roots']['database']['path']); identity = target['roots']['database']
        pg = DockerPostgres(root=dbroot, instance_id=target['deployment_id'], owner_id=owner['owner_id'],
            image=profile['postgres_image'], uid=profile['postgres_uid'], gid=profile['postgres_gid'],
            password=owner['postgres_password'], network=binding['name'], network_id=binding['id'],
            expected_root_identity={key:identity[key] for key in ('device','inode','mount_id')})
        context.intent('directory','postgres',{'root':'database','relative':pg.name})
        context.intent('container',pg.name,{'role':'postgres','name':pg.name,'image':pg.image,'owner_id':owner['owner_id']})
        def pg_created(identifier):
            context.observe(pg.name, {'id':identifier}); context.observe('postgres', directory_identity(pg.directory)); hold.check()
        pg.ensure(on_created=pg_created)
        environments=self._environments(source,target,profile,owner,values,pg)
        migration=environments['migration']
        if vault.get_or_create('restore-env:' + context.request_id, lambda:environments) != environments:
            raise InstallConflict('原恢复环境已变化，未覆盖。')
        service = DockerService(release=release, instance_id=source['business_instance_id'], deployment_id=target['deployment_id'],
            owner_id=owner['owner_id'], image=profile['service_image'], image_contract=profile['image_contract'],
            control_root=service_control, network=binding['name'], network_id=binding['id'],
            media_root=media, temporary_root=temporary)
        contract = self._hash({'input_hash':context.row['input_hash'],'epoch':context.epoch,'archive':prepared.binding.archive_sha256})
        provision = RestoreJob(service, context.request_id, contract, action='provision', expected_database=values['database'])
        payload = _encoded({'operation_id':context.request_id,'instance_id':target['deployment_id'],
            'admin_password':owner['postgres_password'],'values':values,'marker_key':marker_key.hex()})
        self._job(context, hold, provision, migration, input=payload)
        key_file = service_control / 'recovery.key'
        with key_file.open('xb') as output:
            key_file.chmod(0o600); output.write(prepared.recovery_key); output.flush(); os.fsync(output.fileno())
        os.chown(key_file,10001,10001); key_file.chmod(0o400)
        os.chown(prepared.ciphertext,10001,10001); prepared.ciphertext.chmod(0o400)
        restore = RestoreJob(service, context.request_id, contract, action='restore', data=recovery, key_file=key_file,
            source=prepared.ciphertext, source_sha256=prepared.binding.archive_sha256, max_bytes=self.max_bytes)
        self._set_state(context, 'restoring')
        result = self._job(context, hold, restore, migration)
        return {'binding':dataclasses.asdict(prepared.binding),'operation':result}

    def _job(self, context, hold, job, environment, *, input=None):
        context.current(); hold.check()
        context.intent('container',job.name,{'role':job.action,'name':job.name,'image':job.service.image,
                                         'owner_id':job.service.labels['siteos.conversations.owner']})
        def created(identifier): context.observe(job.name, {'id':identifier}); hold.check()
        result = job.run(environment, on_created=created, input=input)
        context.current(); row = job.inspected()
        job.remove_finished(row['Id'])
        return result
