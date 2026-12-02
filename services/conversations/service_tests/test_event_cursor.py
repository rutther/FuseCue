from django.test import TestCase
from siteos_conversations.models import Event
from service_tests.test_workspace import WorkspaceFixture


class EventCursorTests(WorkspaceFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.url = f'/api/v1/workspaces/{self.workspace.pk}/events/'

    def test_late_visible_lower_source_id_is_not_lost_after_advancing_cursor(self):
        # Deterministic visibility ordering; real concurrent PG coverage is separate.
        high = Event.objects.create(pk=90002, site=self.workspace, conversation=self.thread,
            event_type='late-test-high', payload={})
        first = self.client.get(self.url).json()
        self.assertIn(high.pk, [row['id'] for row in first['results']])
        self.assertIn('next_cursor', first)
        late = Event.objects.create(pk=90001, site=self.workspace, conversation=self.thread,
            event_type='late-test-low', payload={})
        second = self.client.get(self.url, {'cursor': first['next_cursor']}).json()
        self.assertEqual([row['id'] for row in second['results']], [late.pk])
        empty = self.client.get(self.url, {'cursor': second['next_cursor']}).json()
        self.assertEqual(empty['results'], [])

    def test_legacy_nonzero_source_cursor_requires_reset_instead_of_silent_skip(self):
        result = self.client.get(self.url, {'after': 90002})
        self.assertEqual(result.status_code, 400)

    def test_cursor_pagination_is_stable_and_does_not_publish_duplicates(self):
        seen = []
        cursor = None
        for _ in range(20):
            query = {'limit': 1}
            if cursor:
                query['cursor'] = cursor
            response = self.client.get(self.url, query)
            self.assertEqual(response.status_code, 200)
            page = response.json()
            seen += [row['id'] for row in page['results']]
            cursor = page.get('next_cursor')
            self.assertIsNotNone(cursor)
            if not page['has_more']:
                break
        self.assertTrue(seen)
        self.assertEqual(len(seen), len(set(seen)))
