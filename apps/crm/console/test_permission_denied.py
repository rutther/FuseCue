from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse

from console.access import GROUP_BY_ROLE, ROLE_MARKETING_OPS


@override_settings(DEBUG=False)
class PermissionDeniedExperienceTests(TestCase):
    def test_authenticated_user_without_role_gets_recoverable_private_page(self):
        user = get_user_model().objects.create_user(
            username='missing-role-operator',
            password='test-password',
        )
        self.client.force_login(user)

        response = self.client.get(reverse('console:lead_workspace_v2'))

        self.assertEqual(response.status_code, 403)
        self.assertContains(
            response,
            '账号尚未配置后台角色',
            status_code=403,
        )
        self.assertContains(response, 'missing-role-operator', status_code=403)
        self.assertContains(response, '重新检查权限', status_code=403)
        self.assertContains(response, '退出并重新登录', status_code=403)
        self.assertContains(response, f'action="{reverse("logout")}"', status_code=403)
        self.assertIn('no-store', response['Cache-Control'])
        self.assertNotContains(response, '销售', status_code=403)
        self.assertNotContains(response, '营销', status_code=403)

    def test_role_based_denial_preserves_403_and_offers_safe_return(self):
        user = get_user_model().objects.create_user(
            username='marketing-only-operator',
            password='test-password',
        )
        user.groups.add(Group.objects.create(name=GROUP_BY_ROLE[ROLE_MARKETING_OPS]))
        self.client.force_login(user)

        response = self.client.get(reverse('console:lead_workspace_v2'))

        self.assertEqual(response.status_code, 403)
        self.assertContains(response, '当前账号不能访问此页面', status_code=403)
        self.assertContains(response, '返回后台首页', status_code=403)
        self.assertNotContains(response, '账号尚未配置后台角色', status_code=403)
