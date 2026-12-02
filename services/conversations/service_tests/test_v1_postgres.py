"""Real concurrency evidence; run explicitly in the disposable PostgreSQL runner."""
import threading
from django.db import connection, connections, transaction
from django.test import TransactionTestCase
from django.utils import timezone
from siteos_conversations import api
from siteos_conversations.models import Event, Message, InboundReceipt
from service_tests.test_workspace import WorkspaceFixture


class V1PostgresTests(WorkspaceFixture, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.assertEqual(connection.vendor, 'postgresql', 'This suite requires real PostgreSQL, never a skipped pass.')

    def test_configuration_serialization_does_not_deadlock_inbound_event_foreign_key(self):
        from siteos_conversations import configuration
        from siteos_conversations.models import ChannelAccount
        site_locked = threading.Event()
        errors = []
        def configure():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout='3s'")
                def authorize(actor):
                    site_locked.set()
                    return ChannelAccount.objects.select_for_update().get(pk=self.account.pk)
                configuration._execute(self.context, 'test.configuration', 'serial-lock-test', {},
                    ChannelAccount, authorize, lambda actor, account: (account, {'inbox_id': self.inbox.pk}))
            except Exception as exc:
                errors.append(type(exc).__name__)
            finally:
                connections.close_all()
        worker = threading.Thread(target=configure)
        try:
            with transaction.atomic():
                ChannelAccount.objects.select_for_update().get(pk=self.account.pk)
                worker.start()
                self.assertTrue(site_locked.wait(5))
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout='5s'")
                Event.objects.create(site=self.workspace, conversation=self.thread,
                    event_type='concurrent-inbound', payload={})
            worker.join(8)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
        finally:
            if worker.ident is not None:
                worker.join(10)

    def test_event_committing_late_after_cursor_advance_is_received(self):
        ready, release = threading.Event(), threading.Event()
        outcomes = {}
        def slow_writer():
            try:
                with transaction.atomic():
                    row = Event.objects.create(site_id=self.workspace.pk, conversation_id=self.thread.pk,
                        event_type='slow-commit', payload={})
                    outcomes['id'] = row.pk
                    ready.set()
                    if not release.wait(10):
                        raise RuntimeError('Timed out waiting for reader')
            except Exception as exc:
                outcomes['error'] = type(exc).__name__
            finally:
                connections.close_all()
        worker = threading.Thread(target=slow_writer)
        worker.start()
        try:
            self.assertTrue(ready.wait(5))
            high = Event.objects.create(site=self.workspace, conversation=self.thread,
                event_type='early-commit', payload={})
            url = f'/api/v1/workspaces/{self.workspace.pk}/events/'
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '2s'")
            first = self.client.get(url)
            self.assertEqual(first.status_code, 200)
            self.assertIn(high.pk, [row['id'] for row in first.json()['results']])
            release.set()
            worker.join(5)
            self.assertFalse(worker.is_alive())
            self.assertNotIn('error', outcomes)
            second = self.client.get(url, {'cursor': first.json()['next_cursor']}).json()
            self.assertEqual([row['id'] for row in second['results']], [outcomes['id']])
        finally:
            release.set()
            worker.join(10)
            with connection.cursor() as cursor:
                cursor.execute('RESET lock_timeout')

    def test_simultaneous_history_live_inbound_has_one_message(self):
        self.account.refresh_from_db()
        payload = dict(site_id=self.workspace.pk, account_id=self.account.pk,
            binding_id=self.account.active_binding_id, external_event_id='concurrent-message',
            external_contact_id='concurrent-contact', display_name='Synthetic', body='One message',
            occurred_at=timezone.now())
        barrier = threading.Barrier(2)
        result, errors = [], []
        def ingest(history):
            try:
                barrier.wait(timeout=5)
                result.append(api.ingest_message(**payload, history=history).pk)
            except Exception as exc:
                errors.append(type(exc).__name__)
            finally:
                connections.close_all()
        workers = [threading.Thread(target=ingest, args=(history,)) for history in (True, False)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(10)
        self.assertTrue(all(not worker.is_alive() for worker in workers))
        self.assertEqual(errors, [])
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0], result[1])
        self.assertEqual(Message.objects.get(pk=result[0]).conversation.unread_count, 1)
        self.assertEqual(InboundReceipt.objects.filter(external_event_id='concurrent-message').count(), 2)
