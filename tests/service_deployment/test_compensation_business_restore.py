"""Full business compensation lifecycle; real Root/ledger, synthetic IO."""
from types import SimpleNamespace
from dataclasses import replace
import hashlib
import uuid
import unittest
from unittest.mock import Mock,patch

import test_compensation_business_scene as scene_fixture
import test_compensation_cleanup as cleanup_fixture
from tools.service_deployer.business_maintenance_job import BusinessMaintenanceJob


def modern_scene():
    class ModernScene(scene_fixture.BusinessCompensationSceneTests):
        def setUp(self):
            super().setUp()
            self.deployment=self.parent['deployment_id'];self.head=self.q.versions.head(self.deployment)
            self.target_state='running';self.foreign=False
            previous=self.p.application
            def application(service):
                value=previous(service)
                if service.image!=self.p.context.service.image:
                    value.inspect.side_effect=lambda *a,**k:{'Id':'8'*64,'State':{
                        'Status':self.target_state,'Running':self.target_state=='running'}}
                return value
            for module in ('upgrade_resources','upgrade_compensation_scene'):
                self.enterContext(patch('tools.service_deployer.'+module+'.LocalApplication',side_effect=application))
            import tools.service_deployer.upgrade_resources as resources
            previous_inventory=resources.DeploymentContainerInventory
            def inventory(*args,**values):
                rows=list(previous_inventory(*args,**values).observe().containers)
                rows=[SimpleNamespace(container_id=r.container_id,status=self.target_state,running=self.target_state=='running')
                    if r.container_id=='8'*64 else r for r in rows]
                if self.foreign:rows.append(SimpleNamespace(container_id='f'*64,status='exited',running=False))
                return SimpleNamespace(observe=lambda:SimpleNamespace(containers=tuple(rows)))
            self.enterContext(patch.object(resources,'DeploymentContainerInventory',side_effect=inventory))
    return ModernScene('runTest')


class CompensationBusinessRestoreTests(unittest.TestCase):
    def test_metadata_only_resource_ids_work_before_and_after_business_cleanup(self):
        self.prepare()
        from tools.service_deployer.retained_upgrades import retained_resource_ids
        from tools.service_deployer.application_versions import ApplicationVersion
        version=ApplicationVersion(**self.q.versions.head(self.f.f.version.deployment_id)['version'])
        before=retained_resource_ids(self.q.coordinator,version)
        with self.q.store._write() as db:
            original_native=db.execute("SELECT container_id FROM application_upgrade_step WHERE request_id=? AND step='database'",[self.f.f.before['id']]).fetchone()[0]
        self.assertIn(original_native,before)
        with self.q.coordinator.exclusive_operation() as permit:
            self.assertEqual(self.f.cleanup.run(self.f.claim(permit),self.f.inspector)['status'],'succeeded')
        after=retained_resource_ids(self.q.coordinator,version)
        self.assertTrue(set(before)<=set(after))
        self.assertEqual(set(after)-set(before),{value['Id'] for value in self.states.values()})
        self.f.unchanged()

    def test_metadata_only_census_still_rejects_authenticated_wrong_driver_image(self):
        self.prepare()
        with self.q.coordinator.exclusive_operation() as permit:
            self.assertEqual(self.f.cleanup.run(self.f.claim(permit),self.f.inspector)['status'],'succeeded')
        import json
        from tools.service_deployer.compensation_business_steps import CompensationBusinessRecords
        from tools.service_deployer.backup_requests import _encoded
        from tools.service_deployer.retained_upgrades import retained_resource_ids
        from tools.service_deployer.application_versions import ApplicationVersion
        from tools.service_deployer.state import InstallConflict
        with self.q.store._write() as db:
            row=db.execute('SELECT * FROM upgrade_compensation_business_step').fetchone()
            value=json.loads(row['document']);value['contract']['image_id']='sha256:'+'f'*64
            document=_encoded(value).decode()
            authentication=CompensationBusinessRecords(self.q).mac(b'intent',{'document':document})
            db.execute('UPDATE upgrade_compensation_business_step SET document=?,authentication=?',[
                document,authentication])
        version=ApplicationVersion(**self.q.versions.head(self.f.f.version.deployment_id)['version'])
        with self.assertRaisesRegex(InstallConflict,'原固定双转换和驱动'):
            retained_resource_ids(self.q.coordinator,version)

    def test_live_readiness_still_requires_modern_close_intent(self):
        self.prepare()
        from tools.service_deployer.compensation_business_steps import CompensationBusinessRecords
        from tools.service_deployer.state import InstallConflict
        with self.q.store._write() as db:
            pub=self.f.cleanup.records.publication(db,self.f.operation)
            db.execute("DELETE FROM application_upgrade_step WHERE request_id=? AND step='business_close'",[
                self.f.f.before['id']])
            with self.assertRaisesRegex(InstallConflict,'缺少关闭记录'):
                CompensationBusinessRecords(self.q).ready(db,pub)

    def prepare(self):
        self.f=cleanup_fixture.CompensationCleanupTests();self.addCleanup(self.f.doCleanups)
        # Inject the six-step scenario only into existing synthetic fixtures;
        # none of the production state/authority/execution methods is replaced.
        with patch('test_upgrade_compensation_stop.scene_fixture.CompensationSceneTests',side_effect=modern_scene):
            self.f.setUp()
        self.q=self.f.q;self.states={};self.business_calls=[];self.restored=False;self.cut=None
        retained=self.f.f
        retained.context=replace(retained.context,paths={**retained.context.paths,
            'service-control':retained.context.service.root})
        self.enterContext(patch('tools.service_deployer.restored_upgrade_inspector.current_restored_components',return_value=retained.context))
        from tools.service_deployer.upgrade_authority import UpgradeAuthority
        self.q.authority=UpgradeAuthority(self.q.coordinator)
        self.grant()
        from tools.service_deployer import compensation_business_steps as business
        self.enterContext(patch.object(business,'BusinessMaintenanceJob',side_effect=self.job))
        from tools.service_deployer.execution_resources import directory_identity
        self.enterContext(patch('tools.service_deployer.compensation_business_capacity.runtime_root',side_effect=lambda service:{
            'path':str(self.q.store.root),**directory_identity(self.q.store.root)}))
        from tools.service_deployer import compensation_business_discovery as discovery
        self.enterContext(patch.object(discovery,'find_business_job',side_effect=lambda name:(self.states.get(name) or {}).get('Id')))
        import tools.service_deployer.upgrade_resources as resources
        previous=resources.DeploymentContainerInventory
        def inventory(*args,**values):
            extra={row['Id'] for row in self.states.values()}
            rows=list(previous(*args,**{**values,'expected_ids':values['expected_ids']-extra}).observe().containers)
            rows.extend(SimpleNamespace(container_id=r['Id'],status=r['State']['Status'],running=r['State']['Running'])
                for r in self.states.values())
            return SimpleNamespace(observe=lambda:SimpleNamespace(containers=tuple(rows)))
        for module in ('upgrade_resources','restored_upgrade_inspector'):
            self.enterContext(patch('tools.service_deployer.'+module+'.DeploymentContainerInventory',side_effect=inventory))

    def grant(self,actions=('cleanup','restore_business'),*,target=None,original=True):
        head=self.q.versions.head(self.f.f.version.deployment_id);version=head['version']
        ticket=self.q.authority.issue({'deployment_id':version['deployment_id'],
            'head_fingerprint':head['fingerprint'],'source_release':version['release_digest'],
            'target_release':target or version['release_digest'],
            'original_id':self.f.f.before['id'] if original else None,'actions':list(actions)})
        binding=self.q.authority.redeem(ticket['token'],client_uid=1000,actor_hint='c'*64,session_hint='d'*64)
        self.f.actor=binding['actor_digest'];self.f.session=binding['session_digest']
        self.binding=binding
        return binding

    def job(self,service,transition,**values):
        job=BusinessMaintenanceJob(service,transition,**values);action=values['action'];reverse=values['compensation']
        job._inspect=Mock(side_effect=lambda name:self.states.get(name))
        def inspected(**kw):
            row=self.states[job.name]
            if row['State']['Status']=='created' and not kw.get('allow_created'):raise ValueError('not yet terminal')
            return row
        job.inspected=Mock(side_effect=inspected);job.inspected_terminal=Mock(side_effect=inspected)
        def run(environment,*,on_created):
            self.assertEqual(environment['CONVERSATIONS_DB_USER'],'migrator')
            identity=hashlib.sha256(job.name.encode()).hexdigest()
            self.states[job.name]={'Id':identity,'RestartCount':0,'State':{'Status':'created','Running':False,'Pid':0}}
            if self.cut=='cid':raise OSError('business create reply lost before start')
            on_created(identity);self.states[job.name]['State'].update(Status='exited',ExitCode=0)
            self.business_calls.append(action)
            if action=='restore':self.restored=True
            if self.cut=='reply':raise OSError('business restore committed but Root reply lost')
            return {'maintenance':{'schema_version':1,'request_id':transition.request_id,
                'installation_id':transition.installation_id,'instance_id':transition.instance_id,
                'contract_hash':hashlib.sha256(transition.document()).hexdigest(),
                'release_digest':reverse.to_release,'epoch':reverse.to_epoch,
                'state':'restored' if self.restored else 'closed','snapshot_hash':'a'*64,'accounts':3,
                'replayed':action=='inspect'}}
        job.run=Mock(side_effect=run)
        return job

    def test_real_compensation_cleanup_restores_original_switches_before_releasing_capacity(self):
        self.prepare()
        with self.q.coordinator.exclusive_operation() as permit:
            result=self.f.cleanup.run(self.f.claim(permit),self.f.inspector)
        self.assertEqual(result['status'],'succeeded');self.assertTrue(self.restored)
        self.assertEqual(self.business_calls,['restore'])
        self.assertEqual(self.q.coordinator.capacity.summary()['active_operations'],0)
        from tools.service_deployer.upgrade_catalog import parse_approval
        self.grant(('upgrade',),target=parse_approval(self.f.f.before['approval_doc']).to_release,original=False)
        self.assertEqual(self.f.next_upgrade()['status'],'queued')
        self.f.unchanged()

    def test_cleanup_only_scope_cannot_restore_or_release_original_peak(self):
        self.prepare();self.grant(('cleanup',))
        with self.q.coordinator.exclusive_operation() as permit:
            with self.assertRaises(PermissionError):self.f.cleanup.run(self.f.claim(permit),self.f.inspector)
            self.assertEqual(self.q.coordinator.capacity.summary()['active_operations'],3)
            with self.q.store._write() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM upgrade_compensation_business_step').fetchone()[0],0)
            self.grant()
            self.assertEqual(self.f.cleanup.run(self.f.claim(permit),self.f.inspector)['status'],'succeeded')
        self.assertEqual(self.business_calls,['restore']);self.f.unchanged()

    def test_cleanup_only_scope_cannot_enqueue_pending_business_restoration(self):
        self.prepare();self.grant(('cleanup',))
        with self.assertRaises(PermissionError):self.f.submit()
        with self.q.store._write() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM upgrade_compensation_cleanup_request').fetchone()[0],0)
        self.assertEqual(self.business_calls,[])

    def test_legacy_cleanup_confirmation_cannot_request_business_restoration(self):
        self.prepare();cleanup=self.f.cleanup
        epoch=cleanup.maintenance_epoch(self.f.operation,actor_digest=self.f.actor,session_digest=self.f.session)
        with self.assertRaises(ValueError):
            cleanup.submit(str(uuid.uuid4()),self.f.operation,expected_epoch=epoch,
                actor_digest=self.f.actor,session_digest=self.f.session,confirmation='FINISH PUBLISHED COMPENSATION')
        self.assertEqual(self.business_calls,[])

    def test_lost_restore_reply_is_observed_under_new_writer_without_second_restore(self):
        self.prepare();self.cut='reply'
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.f.claim(permit)
            with self.assertRaises(OSError):self.f.cleanup.run(old,self.f.inspector)
            self.assertTrue(self.restored)
            self.assertEqual(self.q.coordinator.capacity.summary()['active_operations'],4)
            self.cut=None
            self.assertEqual(self.f.cleanup.run(self.f.claim(permit),self.f.inspector)['status'],'succeeded')
        self.assertEqual(self.business_calls,['restore','inspect'])
        with self.q.store._write() as db:
            old_result=db.execute('SELECT container_id,result_doc FROM upgrade_compensation_business_step WHERE writer_id=? AND action=?',
                [old.row['id'],'restore']).fetchone()
            self.assertIsNotNone(old_result['container_id']);self.assertIsNone(old_result['result_doc'])
        self.f.unchanged()

    def test_business_restored_before_capacity_failure_only_retries_cleanup(self):
        self.prepare()
        with self.q.coordinator.exclusive_operation() as permit:
            with patch.object(self.q.coordinator.capacity,'complete_verified',side_effect=OSError('host commit unavailable')):
                with self.assertRaises(OSError):self.f.cleanup.run(self.f.claim(permit),self.f.inspector)
            self.assertTrue(self.restored)
            self.assertEqual(self.q.coordinator.capacity.summary()['active_operations'],4)
            self.grant(('cleanup',))
            self.assertEqual(self.f.cleanup.run(self.f.claim(permit),self.f.inspector)['status'],'succeeded')
        self.assertEqual(self.business_calls,['restore']);self.f.unchanged()

    def test_lost_created_cid_is_discovered_by_new_writer_and_original_null_is_preserved(self):
        self.prepare();self.cut='cid'
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.f.claim(permit)
            with self.assertRaises(OSError):self.f.cleanup.run(old,self.f.inspector)
            self.assertFalse(self.restored);self.assertEqual(self.business_calls,[])
            self.cut=None
            self.assertEqual(self.f.cleanup.run(self.f.claim(permit),self.f.inspector)['status'],'succeeded')
        self.assertEqual(self.business_calls,['inspect','restore'])
        with self.q.store._write() as db:
            raw=db.execute('SELECT container_id,result_doc FROM upgrade_compensation_business_step WHERE writer_id=? AND action=?',
                [old.row['id'],'restore']).fetchone()
            self.assertEqual(tuple(raw),(None,None))
            self.assertEqual(db.execute('SELECT count(*) FROM upgrade_compensation_business_discovery').fetchone()[0],1)
        self.assertEqual(len(self.states),3);self.f.unchanged()

    def test_business_pending_status_requires_restore_scope_and_names_the_real_action(self):
        self.prepare()
        from tools.service_deployer.compensation_status import CompensationStatus
        from tools.service_deployer.compensation_ui_protocol import status_record
        original=self.f.f.before['id'];deployment=self.f.f.version.deployment_id
        status=CompensationStatus(self.q,ready=True,cleanup_ready=True)
        def read():return status.read(original,deployment,actor_digest=self.f.actor,session_digest=self.f.session)
        state=read();self.assertEqual(state['reason'],'business_restore_pending');self.assertTrue(state['can_cleanup'])
        rendered=status_record(state,deployment,original)
        self.assertEqual(rendered['actions'][0]['label'],'恢复业务并收尾')
        self.assertIn('恢复原业务开关',rendered['actions'][0]['confirmation_label'])
        self.grant(('cleanup',));state=read()
        self.assertEqual(state['reason'],'authorization_required');self.assertFalse(state['can_cleanup'])

    def test_active_missing_cid_candidate_cannot_be_adopted_or_replayed(self):
        self.prepare();self.cut='cid'
        with self.q.coordinator.exclusive_operation() as permit:
            with self.assertRaises(OSError):self.f.cleanup.run(self.f.claim(permit),self.f.inspector)
            self.cut=None;candidate=next(iter(self.states.values()))
            candidate['State'].update(Status='running',Running=True)
            with self.assertRaises(ValueError):self.f.cleanup.run(self.f.claim(permit),self.f.inspector)
            with self.q.store._write() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM upgrade_compensation_business_discovery').fetchone()[0],0)
            self.assertEqual(self.q.coordinator.capacity.summary()['active_operations'],4)
            self.assertEqual(self.business_calls,[])
            candidate['State'].update(Status='created',Running=False)
            self.assertEqual(self.f.cleanup.run(self.f.claim(permit),self.f.inspector)['status'],'succeeded')
        self.assertEqual(self.business_calls,['inspect','restore']);self.f.unchanged()

    def test_full_metadata_disk_refuses_business_child_before_create_or_restore(self):
        self.prepare()
        from tools.service_deployer.capacity import CapacityError
        with self.q.coordinator.exclusive_operation() as permit:
            with patch.object(self.q.coordinator.capacity,'_space',side_effect=CapacityError('runtime metadata disk full')):
                with self.assertRaises(CapacityError):self.f.cleanup.run(self.f.claim(permit),self.f.inspector)
        self.assertFalse(self.restored);self.assertEqual(self.states,{})
        self.assertEqual(self.q.coordinator.capacity.summary()['active_operations'],3)

    def test_child_capacity_commit_reply_loss_uses_fresh_audit_without_new_restore(self):
        self.prepare();ledger=self.q.coordinator.capacity
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.f.claim(permit);identity=str(uuid.uuid5(uuid.UUID(old.row['id']),'compensation-business-restore'))
            complete=ledger.complete_verified
            def lost(*args,**values):
                result=complete(*args,**values)
                if args[1]==identity:raise OSError('child ledger committed; acknowledgement lost')
                return result
            with patch.object(ledger,'complete_verified',side_effect=lost):
                with self.assertRaises(OSError):self.f.cleanup.run(old,self.f.inspector)
            self.assertTrue(ledger.completed(identity,self.f.f.version.deployment_id,epoch=old.row['root_epoch']))
            with self.q.store._write() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM upgrade_compensation_business_capacity_completion').fetchone()[0],0)
            self.grant(('cleanup',))
            self.assertEqual(self.f.cleanup.run(self.f.claim(permit),self.f.inspector)['status'],'succeeded')
        self.assertEqual(self.business_calls,['restore']);self.assertEqual(ledger.summary()['active_operations'],0)
        self.f.unchanged()

    def test_revocation_at_child_host_commit_keeps_child_and_original_reservations(self):
        self.prepare();ledger=self.q.coordinator.capacity
        with self.q.coordinator.exclusive_operation() as permit:
            old=self.f.claim(permit);boundary=old.business_capacity_boundary;grant=self.binding['grant_id']
            def revoke():
                # Fault injection emulates a different Root process revoking
                # before the production query-only commit boundary opens.
                self.q.authority.revoke(grant);return boundary()
            with patch.object(old,'business_capacity_boundary',side_effect=revoke):
                with self.assertRaises(PermissionError):self.f.cleanup.run(old,self.f.inspector)
            self.assertEqual(ledger.summary()['active_operations'],4)
            with self.q.store._write() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM upgrade_compensation_business_capacity_completion').fetchone()[0],0)
            self.grant(('cleanup',))
            self.assertEqual(self.f.cleanup.run(self.f.claim(permit),self.f.inspector)['status'],'succeeded')
        self.assertEqual(self.business_calls,['restore']);self.f.unchanged()
