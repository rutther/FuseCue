"""Actual service mutation boundary; source SQLite is not PG function proof."""
import importlib.util
from unittest.mock import Mock,MagicMock,patch
from django.db import DatabaseError
from django.test import RequestFactory,SimpleTestCase,TestCase
from service_tests.test_workspace import WorkspaceFixture


class BusinessAdmissionTests(SimpleTestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('service.business_admission'),
            'Paused channels alone do not prevent API, note or configuration writes')
        from service import business_admission
        self.module=business_admission
        self.factory=RequestFactory()

    def test_mutating_workspace_requests_stop_before_view_and_do_not_acknowledge_a_write(self):
        for method,path in (('post','/api/v1/workspaces/1/conversations/2/notes/'),
                ('post','/app/workspaces/1/teams/'),('put','/api/v1/workspaces/1/attachment-uploads/abc/')):
            view=Mock();middleware=self.module.BusinessMaintenanceMiddleware(view)
            with self.subTest(path=path),patch.object(self.module,'allowed',return_value=False):
                response=middleware(getattr(self.factory,method)(path))
                self.assertEqual(response.status_code,503);self.assertEqual(response['Retry-After'],'30')
                view.assert_not_called()

    def test_reads_authentication_and_other_service_routes_remain_accessible(self):
        view=Mock(return_value=object());middleware=self.module.BusinessMaintenanceMiddleware(view)
        for request in (self.factory.get('/api/v1/workspaces/1/conversations/'),
                self.factory.get('/app/workspaces/1/inbox/'),self.factory.post('/login/'),
                self.factory.post('/oauth/token/'),self.factory.get('/health/ready')):
            with patch.object(self.module,'allowed',return_value=False) as checked:
                self.assertIs(middleware(request),view.return_value);checked.assert_not_called()

    def test_missing_or_unavailable_admission_function_is_fail_closed(self):
        db=MagicMock(vendor='postgresql');cursor=db.cursor.return_value.__enter__.return_value
        for result in ((False,),(None,),(1,),(),(True,False)):
            cursor.fetchone.return_value=result
            with self.subTest(result=result),patch.object(self.module,'connection',db):
                self.assertFalse(self.module.allowed())
        cursor.fetchone.return_value=(True,)
        with patch.object(self.module,'connection',db):self.assertTrue(self.module.allowed())
        db.cursor.side_effect=DatabaseError('private database diagnostic canary')
        with patch.object(self.module,'connection',db):self.assertFalse(self.module.allowed())

    def test_domain_guard_refuses_background_writes_too(self):
        from contextlib import nullcontext
        with patch.object(self.module,'allowed',return_value=False),\
                patch.object(self.module.transaction,'atomic',return_value=nullcontext()):
            for kind in ('write','receive','send'):
                with self.subTest(kind=kind),self.assertRaises(self.module.MaintenanceUnavailable):
                    with self.module.command_guard(kind):self.fail('Mutation must not start')


class BusinessDomainAdmissionTests(WorkspaceFixture,TestCase):
    def test_actual_http_notes_stop_with_503_while_queue_remains_readable(self):
        import json
        from siteos_conversations.models import Message
        url=f'/api/v1/workspaces/{self.workspace.pk}/conversations/{self.thread.pk}/notes/'
        with patch('service.business_admission.allowed',return_value=False):
            response=self.client.post(url,json.dumps({'body':'must remain unsent','expected_revision':self.thread.revision}),
                content_type='application/json',HTTP_IDEMPOTENCY_KEY='held-note')
            self.assertEqual(response.status_code,503)
            self.assertEqual(response.json()['error']['code'],'maintenance_in_progress')
            self.assertEqual(self.client.get(self.root+'inbox/').status_code,200)
        self.assertFalse(Message.objects.filter(direction='internal').exists())

    def test_actual_domain_note_configuration_and_receive_guards_precede_database_changes(self):
        from service.business_admission import MaintenanceUnavailable
        from siteos_conversations import api,configuration
        from siteos_conversations.models import Message,Inbox,AccountBinding
        from django.utils import timezone
        counts=(Message.objects.count(),Inbox.objects.count())
        with patch('service.business_admission.allowed',return_value=False):
            with self.assertRaises(MaintenanceUnavailable):
                api.add_note(self.context,self.thread.pk,body='held',expected_revision=self.thread.revision,idempotency_key='held')
            with self.assertRaises(MaintenanceUnavailable):
                configuration.create_inbox(self.context,name='Held',idempotency_key='held-inbox')
            with self.assertRaises(MaintenanceUnavailable):
                api.ingest_message(site_id=self.workspace.pk,account_id=self.account.pk,
                    binding_id=AccountBinding.objects.get(account=self.account).pk,external_event_id='held-receive',
                    external_contact_id='synthetic',display_name='Synthetic',body='held',occurred_at=timezone.now())
        self.assertEqual((Message.objects.count(),Inbox.objects.count()),counts)

    def test_private_media_is_rejected_before_source_bytes_or_storage_are_touched(self):
        import uuid
        from service.business_admission import MaintenanceUnavailable
        from service import media
        source=Mock()
        with patch('service.business_admission.allowed',return_value=False):
            with self.assertRaises(MaintenanceUnavailable):
                media.reserve(self.context,1,key='held-media',filename='held.txt',content_type='text/plain',
                    size_bytes=1,sha256='a'*64)
            with self.assertRaises(MaintenanceUnavailable):media.upload(self.context,uuid.uuid4(),source)
        source.read.assert_not_called()
