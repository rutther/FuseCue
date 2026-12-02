"""Durable website request fences; actual agent/PG journeys are separate gates."""
import copy
from datetime import timedelta
import json
import uuid
from unittest.mock import patch
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.test import TransactionTestCase, override_settings
from pluginhost.models import ServiceInstallRequest
from pluginhost.tests.test_service_install_client import AGENTS


@override_settings(SITEOS_SERVICE_INSTALL_AGENTS=AGENTS,SITEOS_PLUGIN_DEPLOYMENT_OPERATOR_GROUPS=())
class ServiceInstallRequestTests(TransactionTestCase):
    def _fixture_teardown(self):
        self.assertTrue(settings.SITEOS_SERVICE_CONNECTOR_TEST)
        # Do not turn off immutable audit triggers to flush this disposable DB.

    def setUp(self):
        self.actor=get_user_model().objects.create_user('install-'+uuid.uuid4().hex,is_staff=True,is_superuser=True)
        self.key=uuid.uuid4()
        self.plan={'instance_id':'owned-target','release_digest':'a'*64,
            'storage':{'program':'data','database':'data','media':'data','backup':'data'},
            'storage_identity':{'data':{'device':1,'inode':2,'mount_id':'owned-mount'}},
            'database_mode':'managed','database_connection':'pg','public_url':'https://conversation.example.invalid/'}
        self.initialization={'username':'owned-admin','password':'Owned-fixture-password-1!',
            'workspace_name':'Owned support','workspace_slug':'owned-support'}

    def prepare(self,**changes):
        from pluginhost.service_install.requests import prepare
        return prepare(self.actor,identity=self.key,target_key='local',plan={**self.plan,**changes})

    def fake(self,record):
        test=self
        class Remote:
            row=None
            queues=0
            def request(self,key):return self.row
            def operation(self,key):return self.row
            def queue(self,key,plan,initialization):
                test.assertFalse(transaction.get_connection().in_atomic_block)
                current=ServiceInstallRequest.objects.get(pk=record.pk)
                test.assertEqual(current.state,'submitting')
                from django.db import connection
                if connection.vendor=='postgresql':
                    observer=connection.copy(alias='owned-install-observer')
                    try:
                        with observer.cursor() as cursor:
                            cursor.execute('SELECT state,lease FROM pluginhost_serviceinstallrequest WHERE id=%s',[record.pk])
                            test.assertEqual(cursor.fetchone(),('submitting',current.lease))
                    finally:
                        observer.close()
                self.queues+=1
                self.row={'id':str(uuid.uuid4()),'status':'queued','phase':'queued','epoch':0,
                          'updated_at':0,'error_code':None,'plan':copy.deepcopy(plan)}
                return self.row
        return Remote()

    def test_request_identity_is_idempotent_and_never_persists_initialization_password(self):
        from pluginhost.service_install.requests import InstallRequestConflict
        record=self.prepare()
        self.assertEqual(self.prepare().pk,record.pk)
        with self.assertRaises(InstallRequestConflict):self.prepare(database_connection='other')
        self.assertNotIn(self.initialization['password'],json.dumps(record.plan))

    def test_origin_metadata_survives_live_readback_without_becoming_a_database_health_flag(self):
        from pluginhost.service_install.requests import submit,refresh
        from pluginhost.service_install.client import InstallationUnavailable
        from django.shortcuts import render
        record=self.prepare();remote=self.fake(record)
        with patch('pluginhost.service_install.requests.ControlClient',return_value=remote):
            record=submit(self.actor,record.pk,self.initialization)
            origin={'id':str(uuid.uuid4()),'installation_id':remote.row['id'],'epoch':1,
                'status':'verified','head_fingerprint':'a'*64,'error_code':''}
            remote.row.update(status='succeeded',phase='health',application_origin=origin)
            record=refresh(self.actor,record.pk)
            self.assertEqual(record.application_origin,origin)
            self.client.force_login(self.actor)
            from django.urls import reverse
            with patch('pluginhost.service_install.views._render',side_effect=lambda request,template,values=None,status=200:
                    render(request,'pluginhost/service_install/'+template+'.html',values or {},status=status)):
                page=self.client.get(reverse('console:system_service_install_request',kwargs={'request_id':record.pk}))
            self.assertContains(page,'版本来源已核验')
            self.assertEqual(remote.queues,1)
            remote.row['application_origin']={**origin,'installation_id':str(uuid.uuid4())}
            with self.assertRaises(InstallationUnavailable):refresh(self.actor,record.pk)

    def test_response_loss_recovers_accepted_operation_without_requeue_or_password(self):
        from pluginhost.service_install.requests import submit,refresh
        from pluginhost.service_install.client import InstallationUnavailable
        record=self.prepare();remote=self.fake(record);original=remote.queue
        def lost(*args):
            original(*args)
            raise InstallationUnavailable('owned response lost')
        remote.queue=lost
        with patch('pluginhost.service_install.requests.ControlClient',return_value=remote):
            result=submit(self.actor,record.pk,self.initialization)
            self.assertEqual(result.state,'unknown')
            result=refresh(self.actor,record.pk)
            self.assertEqual(result.state,'accepted')
            self.assertEqual(str(result.remote_id),remote.row['id'])
            submit(self.actor,record.pk,self.initialization)
            self.assertEqual(remote.queues,1)

    def test_live_claim_and_cross_actor_are_rejected_before_network(self):
        from pluginhost.service_install.requests import submit,refresh,InstallRequestConflict
        from django.utils import timezone
        record=self.prepare()
        ServiceInstallRequest.objects.filter(pk=record.pk).update(state='submitting',lease=uuid.uuid4(),started_at=timezone.now())
        other=get_user_model().objects.create_user('other-'+uuid.uuid4().hex,is_staff=True,is_superuser=True)
        with patch('pluginhost.service_install.requests.ControlClient') as remote:
            with self.assertRaises(InstallRequestConflict):submit(self.actor,record.pk,self.initialization)
            with self.assertRaises(PermissionDenied):refresh(other,record.pk)
            remote.assert_not_called()

    def test_changed_agent_instance_and_revoked_operator_cannot_submit(self):
        from pluginhost.service_install.requests import submit,InstallRequestConflict
        record=self.prepare()
        changed={'local':{**AGENTS['local'],'instance_id':'replaced-target'}}
        with override_settings(SITEOS_SERVICE_INSTALL_AGENTS=changed),patch('pluginhost.service_install.requests.ControlClient') as remote:
            with self.assertRaises(InstallRequestConflict):submit(self.actor,record.pk,self.initialization)
            remote.assert_not_called()
        get_user_model().objects.filter(pk=self.actor.pk).update(is_active=False)
        with self.assertRaises(PermissionDenied):submit(self.actor,record.pk,self.initialization)

    def test_outer_transaction_rejected_and_unknown_request_missing_remains_unknown(self):
        from pluginhost.service_install.requests import submit,refresh,InstallRequestConflict
        record=self.prepare();remote=self.fake(record)
        with transaction.atomic(),self.assertRaises(InstallRequestConflict):submit(self.actor,record.pk,self.initialization)
        ServiceInstallRequest.objects.filter(pk=record.pk).update(state='unknown')
        with patch('pluginhost.service_install.requests.ControlClient',return_value=remote):
            result=refresh(self.actor,record.pk)
        self.assertEqual(result.state,'unknown')
        self.assertEqual(remote.queues,0)

    def test_preparation_rejects_secret_fields_before_any_database_record(self):
        from pluginhost.service_install.requests import InstallRequestConflict
        with self.assertRaises(InstallRequestConflict):self.prepare(admin_password='must-not-persist')
        self.assertFalse(ServiceInstallRequest.objects.filter(pk=self.key).exists())
        with self.assertRaises(InstallRequestConflict):self.prepare(storage_identity={'data':{'token':'must-not-persist'}})
        self.assertFalse(ServiceInstallRequest.objects.filter(pk=self.key).exists())

    def test_expired_submission_with_no_remote_receipt_becomes_unknown_without_queueing(self):
        from django.utils import timezone
        from pluginhost.service_install.requests import refresh
        record=self.prepare();remote=self.fake(record)
        ServiceInstallRequest.objects.filter(pk=record.pk).update(state='submitting',lease=uuid.uuid4(),
            started_at=timezone.now()-timedelta(minutes=2))
        with patch('pluginhost.service_install.requests.ControlClient',return_value=remote):result=refresh(self.actor,record.pk)
        self.assertEqual(result.state,'unknown')
        self.assertIsNone(result.lease)
        self.assertEqual(remote.queues,0)
