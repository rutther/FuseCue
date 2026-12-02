import sys
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import connection, IntegrityError, transaction
from django.db.migrations.loader import MigrationLoader
from django.test import TestCase
from django.test import Client
from django.conf import settings
from django.utils import timezone

from identity.models import Workspace, Membership, ExternalIdentity
from identity.access import context_for
from siteos_conversations import api, configuration
from siteos_conversations.models import Inbox, InboxMember, ChannelAccount, Connection, AccountBinding, Message


class IndependenceTests(TestCase):
    def setUp(self):
        self.workspace = Workspace.objects.create(name='Independent team', slug='independent')
        self.other = Workspace.objects.create(name='Other team', slug='other')
        self.user = get_user_model().objects.create_user('operator', is_staff=True)
        self.membership = Membership.objects.create(workspace=self.workspace, user=self.user, role='admin')

    def test_real_migrations_have_no_main_system_dependency(self):
        self.assertTrue({'console', 'leads', 'marketing', 'sitecore', 'pluginhost'}.isdisjoint(apps.app_configs))
        self.assertFalse(any(key[0] in ('sitecore', 'leads', 'marketing', 'pluginhost')
                             for key in MigrationLoader(connection).graph.nodes))
        self.assertEqual(Inbox._meta.get_field('site').remote_field.model, Workspace)
        self.assertNotIn('sitecore.models', sys.modules)

    def test_service_cookie_names_do_not_collide_with_website_defaults(self):
        self.assertNotEqual(settings.SESSION_COOKIE_NAME, 'sessionid')
        self.assertNotEqual(settings.CSRF_COOKIE_NAME, 'csrftoken')
        self.assertTrue(settings.SESSION_COOKIE_NAME.startswith('cv_'))

    def test_existing_domain_handles_inbound_note_and_close_without_main_system(self):
        context = context_for(self.user, self.workspace.pk)
        inbox = configuration.create_inbox(context, name='Support', idempotency_key='inbox')
        account = configuration.create_account(context, inbox_id=inbox.pk, name='Account', channel='fixture', idempotency_key='account')
        link = Connection.objects.create(site=self.workspace, label='Fixture', provider='fixture', enabled=True)
        binding = AccountBinding.objects.create(account=account, connection=link, sequence=1, provider_scope='test')
        ChannelAccount.objects.filter(pk=account.pk).update(active_binding=binding, state='ready', receive_enabled=True)
        message = api.ingest_message(site_id=self.workspace.pk, account_id=account.pk, binding_id=binding.pk,
                    external_event_id='fixture-1', external_contact_id='customer', display_name='Customer',
                    body='Question', occurred_at=timezone.now())
        thread = message.conversation
        api.add_note(context, thread.pk, body='Internal note', expected_revision=thread.revision, idempotency_key='note')
        thread.refresh_from_db()
        api.set_status(context, thread.pk, status='closed', expected_revision=thread.revision, idempotency_key='close')
        thread.refresh_from_db()
        self.assertEqual(thread.status, 'closed')
        self.assertEqual(list(Message.objects.order_by('id').values_list('direction', flat=True)), ['inbound', 'internal'])

    def test_membership_revocation_and_workspace_scope_are_rechecked(self):
        with self.assertRaises(PermissionDenied):
            context_for(self.user, self.other.pk)
        self.membership.enabled = False
        self.membership.save()
        with self.assertRaises(PermissionDenied):
            context_for(self.user, self.workspace.pk)

    def test_external_subject_has_unique_issuer_and_is_never_matched_by_email(self):
        ExternalIdentity.objects.create(user=self.user, issuer='https://issuer.example', subject='abc')
        second = get_user_model().objects.create_user('second', email='same@example.invalid')
        ExternalIdentity.objects.create(user=second, issuer='https://other.example', subject='abc')
        with transaction.atomic(), self.assertRaises(IntegrityError):
            ExternalIdentity.objects.create(user=second, issuer='https://issuer.example', subject='abc')

    def test_own_login_csrf_and_logout_without_main_system(self):
        self.user.set_password('isolated-operator-password')
        self.user.save()
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(client.get('/app/').status_code, 302)
        page = client.get('/login/')
        self.assertEqual(page.status_code, 200)
        self.assertEqual(client.post('/login/', {'username': 'operator', 'password': 'isolated-operator-password'}).status_code, 403)
        token = client.cookies[settings.CSRF_COOKIE_NAME].value
        response = client.post('/login/', {'username': 'operator', 'password': 'isolated-operator-password',
                                          'csrfmiddlewaretoken': token})
        self.assertEqual(response.status_code, 302)
        self.assertContains(client.get('/app/'), self.workspace.name)
        self.assertNotContains(client.get('/app/'), self.other.name)
        self.assertEqual(client.get('/logout/').status_code, 405)
        token = client.cookies[settings.CSRF_COOKIE_NAME].value
        self.assertEqual(client.post('/logout/', {'csrfmiddlewaretoken': token}).status_code, 302)
        self.assertEqual(client.get('/app/').status_code, 302)

    def test_local_health_does_not_expose_database_or_identity_information(self):
        self.assertEqual(self.client.get('/health/live').json(), {'status': 'alive'})
