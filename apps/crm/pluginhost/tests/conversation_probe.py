"""Domain/PG checks in a fresh process loading the installed signed wheel only."""
import json
import os
from pathlib import Path
import sys

APP = Path(__file__).resolve().parents[2]


def main():
    root, site_id, actor_id = Path(sys.argv[1]).resolve(), int(sys.argv[2]), int(sys.argv[3])
    if os.environ.get('SITEOS_PLUGIN_NATIVE_TEST') != '1' or not root.name.startswith('siteos-installer-test-'):
        raise SystemExit('Explicit native synthetic installation required')
    sys.path[:0] = [str(root), str(APP)]
    import django
    django.setup()
    from django.db import connection, connections, close_old_connections
    if connection.vendor != 'postgresql' or not connection.settings_dict['NAME'].startswith('pluginhost_driver_'):
        raise SystemExit('Wrong synthetic PostgreSQL database')
    import siteos_conversations
    if not Path(siteos_conversations.__file__).resolve().is_relative_to(root / 'runtime/generations'):
        raise SystemExit('Domain probe imported source instead of the installed wheel')
    from django.test.runner import DiscoverRunner
    tests_path = APP / 'first_party/siteos-conversations/tests'
    if not tests_path.is_dir():
        tests_path = APP.parents[1] / 'plugins/siteos-conversations/tests'
    if not (tests_path / 'test_core.py').is_file():
        raise SystemExit('Installed-domain test suite is missing from the source checkout')
    sys.path.insert(0, str(tests_path))

    class ExistingFixtureRunner(DiscoverRunner):
        def setup_databases(self, **kwargs):
            return None
        def teardown_databases(self, old_config, **kwargs):
            return None
        def run_suite(self, suite, **kwargs):
            self.test_result = super().run_suite(suite, **kwargs)
            return self.test_result

    runner = ExistingFixtureRunner(verbosity=1, interactive=False)
    from contextlib import redirect_stdout
    # Django's discovery summary is human output, not part of the JSON protocol.
    with redirect_stdout(sys.stderr):
        failures = runner.run_tests(['test_core', 'test_workspace', 'test_configuration'])
    if failures:
        raise SystemExit('Installed core unit contracts failed')
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from django.contrib.auth import get_user_model
    from django.utils import timezone
    from pluginhost.sdk_access import require_access
    from sitecore.models import Site
    from siteos_conversations import api, configuration
    from siteos_conversations.models import Inbox, InboxMember, Connection, ChannelAccount, AccountBinding, Conversation, Message
    site, actor = Site.objects.get(pk=site_id), get_user_model().objects.get(pk=actor_id)
    inbox = Inbox.objects.create(site=site, name='Installed core PG fixture')
    InboxMember.objects.create(inbox=inbox, user=actor, role='manager')
    link = Connection.objects.create(site=site, label='Synthetic no-egress', provider='isolated', enabled=True)
    account = ChannelAccount.objects.create(inbox=inbox, name='Synthetic account', channel='isolated',
                                           state='ready', receive_enabled=True)
    binding = AccountBinding.objects.create(account=account, connection=link, sequence=1, provider_scope='isolated-a')
    account.active_binding = binding
    account.save(update_fields=['active_binding'])
    stamp = timezone.now()

    def compete(call):
        barrier = Barrier(2)
        def worker(index):
            close_old_connections()
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET statement_timeout='8s'")
                    cursor.execute("SET lock_timeout='5s'")
                    cursor.execute('SELECT pg_backend_pid()')
                    pid = cursor.fetchone()[0]
                barrier.wait(timeout=5)
                try:
                    return ('ok', call(index), pid)
                except api.CommandConflict:
                    return ('conflict', None, pid)
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(worker, range(2)))
        if results[0][2] == results[1][2]:
            raise AssertionError('Concurrency probe did not use independent PostgreSQL connections')
        return results

    def ingest(index):
        return api.ingest_message(site_id=site.pk, account_id=account.pk, binding_id=binding.pk,
                external_event_id='same-event', external_contact_id='same-contact', display_name='Synthetic installed client',
                body='Synthetic installed package inbound', occurred_at=stamp).pk
    incoming = compete(ingest)
    if any(row[0] != 'ok' for row in incoming) or incoming[0][1] != incoming[1][1]:
        raise AssertionError('Concurrent inbound receipt was not idempotent')
    thread = Conversation.objects.get(account=account)
    if thread.unread_count != 1 or Message.objects.filter(conversation=thread).count() != 1:
        raise AssertionError('Concurrent inbound created duplicate unread work')
    context = require_access(actor, 'siteos.conversations', site.pk)
    def note(index):
        return api.add_note(context, thread.pk, body='Synthetic internal note', expected_revision=thread.revision,
                            idempotency_key='note-race-' + str(index)).pk
    commands = compete(note)
    if sorted(row[0] for row in commands) != ['conflict', 'ok']:
        raise AssertionError('Concurrent expected-revision commands both changed the thread')
    if Message.objects.filter(conversation=thread).count() != 2:
        raise AssertionError('Concurrent command wrote duplicate notes')
    def create_draft(index):
        return configuration.create_account(context, inbox_id=inbox.pk, name='Concurrent draft',
                    channel='isolated', idempotency_key='same-draft').pk
    drafts = compete(create_draft)
    if any(row[0] != 'ok' for row in drafts) or drafts[0][1] != drafts[1][1]:
        raise AssertionError('Concurrent configuration was not idempotent')
    if ChannelAccount.objects.filter(inbox=inbox, name='Concurrent draft', state='draft', send_enabled=False, receive_enabled=False).count() != 1:
        raise AssertionError('Draft configuration activated delivery or created duplicate accounts')
    print(json.dumps({'database': connection.vendor, 'tests_run': runner.test_result.testsRun,
                      'installed_code_only': True, 'package_file': str(Path(siteos_conversations.__file__).resolve()),
                      'concurrency_checks': 3, 'connection_pids': [[row[2] for row in rows] for rows in (incoming, commands, drafts)],
                      'message_count': 2, 'outbound_count': Message.objects.filter(direction='outbound').count()}))


if __name__ == '__main__':
    main()
