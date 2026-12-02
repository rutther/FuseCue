from django.test import TestCase
from siteos_conversations.models import Event
from service_tests.test_workspace import WorkspaceFixture


class RuntimeLabelTests(WorkspaceFixture, TestCase):
    def test_contact_preference_has_human_action_and_unknown_keys_stay_in_diagnostics(self):
        for name in ('conversation.contact_preference_changed', 'future.operation'):
            Event.objects.create(site=self.workspace, conversation=self.thread, event_type=name, payload={})
        response = self.client.get(self.root+'runtime/')
        self.assertEqual(response.status_code, 200)
        rows = {row.event_type: row for row in response.context['events']}
        self.assertEqual(rows['conversation.contact_preference_changed'].label, '联系偏好已更新')
        self.assertEqual(rows['future.operation'].label, '其他会话操作')
        self.assertContains(response, '<summary>查看诊断</summary>', html=True)
        self.assertContains(response, '会话 #'+str(self.thread.pk))
