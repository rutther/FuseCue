from datetime import timedelta
from urllib.parse import parse_qs, urlsplit
from django.test import TestCase
from django.utils import timezone
from siteos_conversations import api
from siteos_conversations.models import Message, Conversation, InboxMember
from service_tests.test_workspace import WorkspaceFixture


class MessageHistoryTests(WorkspaceFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.time = timezone.now() - timedelta(days=1)
        self.thread.messages.update(occurred_at=self.time)
        Message.objects.bulk_create([Message(conversation=self.thread, direction='inbound',
            state='received', body=f'History {i}', occurred_at=self.time) for i in range(129)])
        self.expected = list(self.thread.messages.order_by('-occurred_at', '-id').values_list('id', flat=True))
        self.url = f'/api/v1/workspaces/{self.workspace.pk}/conversations/{self.thread.pk}/messages/'

    def history(self, cursor=None, **query):
        if cursor is not None:
            query['cursor'] = cursor
        response = self.client.get(self.url, query)
        self.assertEqual(response.status_code, 200, response.content[:300])
        return response.json()

    def test_same_timestamp_late_arrivals_and_roundtrip_keep_the_original_snapshot(self):
        first = self.history()
        cursor = first['pagination'].get('next_cursor')
        self.assertTrue(cursor, 'History must provide a stable continuation, not only page=2')
        late = Message.objects.create(conversation=self.thread, direction='inbound', state='received',
            occurred_at=self.time - timedelta(days=1), body='Late old event')
        newest = Message.objects.create(conversation=self.thread, direction='inbound', state='received',
            occurred_at=timezone.now(), body='New event during history navigation')
        second = self.history(cursor)
        self.assertEqual(second['results'], self.history(cursor)['results'], 'Replaying a cursor must return the same boundary')
        third = self.history(second['pagination']['next_cursor'])
        ids = [row['id'] for page in (first, second, third) for row in page['results']]
        self.assertEqual(ids, self.expected)
        self.assertNotIn(late.pk, ids)
        self.assertNotIn(newest.pk, ids)
        self.assertIsNone(third['pagination']['next_cursor'])
        back = self.history(third['pagination']['previous_cursor'])
        self.assertEqual(back['results'], second['results'])
        back_first = self.history(back['pagination']['previous_cursor'])
        self.assertEqual(back_first['results'], first['results'])
        self.assertIsNone(back_first['pagination']['previous_cursor'])
        refreshed = self.history()
        self.assertEqual(refreshed['results'][0]['id'], newest.pk)
        self.assertEqual(refreshed['pagination']['total'], 132)

    def test_cursor_cannot_change_thread_size_order_or_workspace_and_permission_is_fresh(self):
        cursor = self.history()['pagination'].get('next_cursor')
        self.assertTrue(cursor)
        other = Conversation.objects.create(account=self.account, external_contact_id='other')
        foreign = self.url.replace(f'/{self.thread.pk}/messages/', f'/{other.pk}/messages/')
        for url, query in ((foreign, {'cursor': cursor}), (self.url, {'cursor': cursor, 'page_size': 20}),
                           (self.url, {'cursor': cursor+'x'}), (self.url, {'cursor': 'x'*4097})):
            result = self.client.get(url, query)
            self.assertEqual(result.status_code, 400)
            self.assertNotIn('History 129', result.content.decode())
        self.member.enabled = False
        self.member.save()
        self.assertEqual(self.client.get(self.url, {'cursor': cursor}).status_code, 403)

    def test_inbox_navigation_uses_real_history_cursor_and_clear_refresh_link(self):
        url = self.root + 'inbox/'
        first = self.client.get(url, {'thread': self.thread.pk})
        self.assertEqual(first.status_code, 200)
        older = first.context['older_url']
        self.assertTrue(parse_qs(urlsplit(older).query).get('messages_cursor'))
        Message.objects.create(conversation=self.thread, direction='inbound', state='received',
            occurred_at=timezone.now(), body='Arrived while reading history')
        second = self.client.get(older)
        self.assertEqual(second.status_code, 200)
        ids = [row.pk for row in second.context['timeline']]
        self.assertEqual(ids, list(reversed(self.expected[50:100])))
        self.assertContains(second, '查看最新消息')
        self.assertNotIn('messages_cursor', second.context['latest_url'])
        for entry in second.context['entries']:
            self.assertNotIn('messages_cursor', entry['url'])
        invalid = self.client.get(url, {'thread': self.thread.pk, 'messages_cursor': 'tampered'})
        self.assertEqual(invalid.status_code, 400)
        self.assertContains(invalid, '重新读取', status_code=400)

    def test_legacy_page_number_contract_is_still_supported(self):
        page = self.history(page=2)
        self.assertEqual([row['id'] for row in page['results']], self.expected[50:100])
        self.assertEqual(page['pagination']['page'], 2)
        self.assertEqual(page['pagination']['next'], 3)
        self.assertEqual(page['pagination']['previous'], 1)
        self.assertEqual(page['pagination']['start'], 51)
        self.assertEqual(page['pagination']['end'], 100)
        self.assertEqual(self.client.get(self.url, {'page': '0'}).status_code, 400)

    def test_empty_history_and_final_short_page(self):
        Message.objects.filter(conversation=self.thread).exclude(pk=self.expected[-1]).delete()
        first = self.history()
        self.assertEqual(len(first['results']), 1)
        self.assertIn('next_cursor', first['pagination'])
        self.assertIsNone(first['pagination']['next_cursor'])

    def test_signed_cursor_scope_sort_direction_and_shape_are_checked(self):
        from django.core import signing
        from siteos_conversations.history import SALT
        token = self.history()['pagination']['next_cursor']
        payload = signing.loads(token, salt=SALT)
        for changes in ({'site': self.other.pk}, {'thread': self.thread.pk+100},
                        {'order': 'id:asc'}, {'direction': 'sideways'}, {'size': True},
                        {'cap': -1}, {'page': True}, {'edge': ['2026-01-01', 1]}):
            with self.subTest(changes=changes):
                cursor = signing.dumps({**payload, **changes}, salt=SALT)
                result = self.client.get(self.url, {'cursor': cursor})
                self.assertEqual(result.status_code, 400)
                self.assertEqual(result.json()['error']['code'], 'invalid_history_cursor')

    def test_inbox_scope_withdrawal_is_checked_even_for_previously_issued_cursor(self):
        cursor = self.history()['pagination']['next_cursor']
        self.member.role = 'viewer'
        self.member.save()
        InboxMember.objects.filter(inbox=self.inbox, user=self.user).delete()
        self.assertEqual(self.client.get(self.url, {'cursor': cursor}).status_code, 404)
        self.assertEqual(self.client.get(self.root+'inbox/',
            {'thread': self.thread.pk, 'messages_cursor': cursor}).status_code, 404)

    def test_empty_thread_retains_legacy_metadata_and_no_continuations(self):
        empty = Conversation.objects.create(account=self.account, external_contact_id='empty-history')
        response = self.client.get(self.url.replace(f'/{self.thread.pk}/messages/', f'/{empty.pk}/messages/'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['results'], [])
        self.assertEqual(response.json()['pagination'], {'page': 1, 'page_size': 50, 'pages': 1,
            'total': 0, 'start': 0, 'end': 0, 'next': None, 'previous': None,
            'next_cursor': None, 'previous_cursor': None})
