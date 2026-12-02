from django.test import SimpleTestCase


class EntryTests(SimpleTestCase):
    def test_public_root_opens_own_workspace_without_permanent_redirect(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/app/')
        self.assertIn('no-store', response.headers['Cache-Control'])

    def test_root_rejects_mutating_methods(self):
        self.assertEqual(self.client.post('/').status_code, 405)
