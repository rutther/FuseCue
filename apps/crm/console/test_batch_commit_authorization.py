"""Actual HTTP batches stop after revocation committed by a second PG connection."""
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
import importlib
import json
import threading
import time
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

import psycopg
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import Group
from django.db import close_old_connections,connection,transaction
from django.test import Client,TransactionTestCase,override_settings
from django.urls import reverse
from django.utils import timezone

from console.access import GROUP_BY_ROLE,ROLE_SALES,ROLE_SALES_MANAGER,ROLE_SYSTEM_ADMIN
from console.models import AuditLog
from console.system_versions import system_user_version_token
from console.task_versions import task_version_token
from leads.models import Activity,LeadFormDefinition,LeadSubmission,SalesTeam,SalesTeamMember,Task
from sitecore.models import Site,SiteLocale


@skipUnless(connection.vendor=='postgresql','Requires real full-SQL batches and separately committed revocation')
@override_settings(DEBUG=False,ALLOWED_HOSTS=['testserver'],SECURE_SSL_REDIRECT=False)
class BatchCommitAuthorizationTests(TransactionTestCase):
    def _fixture_teardown(self):
        # Unique sites/users in the driver's owned, disposable full-SQL database.
        return None

    def exercise(self,action,mode=None,*,before_first=False,concurrent_trash=False):
        token=uuid4().hex[:12]
        site=Site.objects.create(code='batch_'+token,name='Synthetic authority',default_locale='en')
        locale=SiteLocale.objects.create(site=site,locale_code='en',label='English',enabled=True,is_default=True)
        team=SalesTeam.objects.create(site=site,code='batch_'+token,name='Synthetic team',enabled=True)
        users=[]
        for index,role in enumerate((ROLE_SALES_MANAGER,ROLE_SALES,ROLE_SALES)):
            user=get_user_model().objects.create_user(username=f'batch_{token}_{index}',password='synthetic-only')
            user.groups.add(Group.objects.get_or_create(name=GROUP_BY_ROLE[role])[0])
            SalesTeamMember.objects.create(team=team,user=user,membership_role='manager' if index==0 else 'member')
            users.append(user)
        actor,old_owner,new_owner=users
        form=LeadFormDefinition.objects.create(site=site,code='batch_'+token,name='Synthetic batch',capi_enabled=False)
        leads=[LeadSubmission.objects.create(site=site,form=form,team=team,assignee=old_owner,
            full_name='Synthetic only',submitted_at=timezone.now(),stage_updated_at=timezone.now(),
            trashed_at=timezone.now() if action=='restore' else None) for _ in range(3)]
        if action=='tasks':
            records=[Task.objects.create(site=site,submission=lead,team=team,owner_user=old_owner,
                title='Synthetic only',due_at=timezone.now(),status='open') for lead in leads]
        else: records=leads
        client=Client(enforce_csrf_checks=True,raise_request_exception=False);client.force_login(actor)
        session_key=client.session.session_key
        client.cookies['csrftoken']='a'*32
        settings=connection.settings_dict
        self.assertEqual(settings['HOST'],'127.0.0.1')
        self.assertEqual(settings['NAME'],'hk_remediation_test')
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_backend_pid()');request_pid=cursor.fetchone()[0]
        revocation_pids=[]
        def revoke():
            with psycopg.connect(host=settings['HOST'],port=settings['PORT'],user=settings['USER'],
                    password=settings['PASSWORD'],dbname=settings['NAME'],sslmode='disable') as other:
                other.execute("SET lock_timeout='4s'")
                revocation_pids.append(other.execute('SELECT pg_backend_pid()').fetchone()[0])
                if mode=='role': other.execute('DELETE FROM auth_user_groups WHERE user_id=%s',[actor.pk])
                elif mode=='disabled': other.execute('UPDATE auth_user SET is_active=false WHERE id=%s',[actor.pk])
                elif mode=='session': other.execute('DELETE FROM django_session WHERE session_key=%s',[session_key])
                elif mode=='password': other.execute('UPDATE auth_user SET password=%s WHERE id=%s',[make_password('synthetic-new-password'),actor.pk])
                else: raise AssertionError('Unknown synthetic revocation')
        if action=='tasks':
            module=importlib.import_module('console.task_views_v2');function='reassign_task_workflow'
            route='task_bulk_assign_v2'
            payload={'owner_user':new_owner.pk,'items_json':json.dumps([
                {'id':record.pk,'version':task_version_token(record.updated_at)} for record in records])}
            audit_action='crm_task_reassigned'
        else:
            module=importlib.import_module('console.lead_views_v2')
            function={'assign':'assign_lead_owner','trash':'move_lead_to_trash','restore':'restore_lead_from_trash'}[action]
            route={'assign':'lead_bulk_assign_v2','trash':'lead_bulk_trash_v2','restore':'lead_bulk_restore_v2'}[action]
            payload={'record_ids':[record.pk for record in records],'assignee_id':new_owner.pk,'reason':'Synthetic test only'}
            audit_action={'assign':'lead_assignment_v2','trash':'lead_moved_to_trash','restore':'lead_restored'}[action]
        original=getattr(module,function)
        first=True
        def commit_then_revoke(*args,**kwargs):
            nonlocal first
            if concurrent_trash and first:
                first=False
                with psycopg.connect(host=settings['HOST'],port=settings['PORT'],user=settings['USER'],
                        password=settings['PASSWORD'],dbname=settings['NAME'],sslmode='disable') as other:
                    other.execute("SET lock_timeout='4s'")
                    revocation_pids.append(other.execute('SELECT pg_backend_pid()').fetchone()[0])
                    other.execute('UPDATE lead_submission SET trashed_at=%s,trashed_by_user_id=%s,trash_reason=%s WHERE id=%s',
                        [timezone.now(),actor.pk,'Synthetic independently committed trash',leads[0].pk])
            result=original(*args,**kwargs)
            if first and mode:
                first=False
                transaction.on_commit(revoke)
            return result
        def resolve_site(*args,**kwargs):
            nonlocal first
            if before_first and first:
                first=False;revoke()
            return site,locale
        hook=patch.object(module,function,side_effect=commit_then_revoke) if (mode and not before_first) or concurrent_trash else nullcontext()
        with patch.object(module,'default_site_locale',side_effect=resolve_site),hook:
            response=client.post(reverse('console:'+route),payload,HTTP_X_CSRFTOKEN='a'*32)
        self.assertEqual(response.status_code,403 if before_first else 207 if mode or concurrent_trash else 200,response.content[:1200])
        body=response.json()
        expected=2 if concurrent_trash else 0 if before_first else 1 if mode else 3
        if action=='tasks':
            self.assertEqual(body['succeeded'],expected)
            if mode:
                self.assertTrue(all(item['status']=='authorization_changed' for item in body['results'][expected:]))
                self.assertIn('登录或操作权限已变化',body['message'])
                self.assertIn('未执行',body['message'])
            changed=list(Task.objects.filter(pk__in=[record.pk for record in records],owner_user=new_owner).order_by('pk').values_list('pk',flat=True))
        else:
            self.assertEqual(body['updated'],expected)
            if mode:
                self.assertEqual([item['id'] for item in body['failures']],[record.pk for record in records[expected:]])
                self.assertTrue(all(item['code']=='authorization_changed' for item in body['failures']))
            rows=LeadSubmission.objects.filter(pk__in=[record.pk for record in records])
            if action=='assign': rows=rows.filter(assignee=new_owner)
            elif action=='trash': rows=rows.filter(trashed_at__isnull=False)
            else: rows=rows.filter(trashed_at__isnull=True)
            changed=list(rows.order_by('pk').values_list('pk',flat=True))
        self.assertEqual(changed,[record.pk for record in (records[1:] if concurrent_trash else records[:expected])])
        self.assertEqual(AuditLog.objects.filter(actor_user=actor,action=audit_action).count(),expected)
        self.assertEqual(Activity.objects.filter(submission_id__in=[lead.pk for lead in leads]).count(),expected)
        if mode or concurrent_trash:
            self.assertEqual(len(revocation_pids),1)
            self.assertNotEqual(request_pid,revocation_pids[0])
        if concurrent_trash:
            leads[0].refresh_from_db()
            self.assertIsNotNone(leads[0].trashed_at)
            self.assertEqual(leads[0].trash_reason,'Synthetic independently committed trash')
            self.assertEqual(body['failures'][0]['id'],leads[0].pk)
            self.assertEqual(body['failures'][0]['code'],'not_found')

    def test_role_revocation_stops_remaining_committed_http_items(self):
        for action in ('assign','trash','restore','tasks'):
            with self.subTest(action=action): self.exercise(action,'role')

    def test_disabled_actor_stops_remaining_committed_http_items(self):
        for action in ('assign','trash','restore','tasks'):
            with self.subTest(action=action): self.exercise(action,'disabled')

    def test_deleted_session_stops_remaining_committed_http_items(self):
        for action in ('assign','trash','restore','tasks'):
            with self.subTest(action=action): self.exercise(action,'session')

    def test_changed_auth_hash_stops_remaining_committed_http_items(self):
        for action in ('assign','trash','restore','tasks'):
            with self.subTest(action=action): self.exercise(action,'password')

    def test_revocation_after_preflight_refuses_every_item_without_side_effects(self):
        for action in ('assign','trash','restore','tasks'):
            with self.subTest(action=action): self.exercise(action,'role',before_first=True)

    def test_unchanged_authority_keeps_normal_batch_success(self):
        for action in ('assign','trash','restore','tasks'):
            with self.subTest(action=action): self.exercise(action)

    def test_independently_committed_trash_survives_rejected_assignment(self):
        self.exercise('assign',concurrent_trash=True)

    def test_admin_edit_and_assignment_to_that_admin_do_not_deadlock(self):
        from console import lead_views_v2,task_views_v2
        for action,target_is_admin in (('assign',True),('tasks',True),('assign',False),('tasks',False)):
            with self.subTest(action=action,target_is_admin=target_is_admin):
                token=uuid4().hex[:12]
                site=Site.objects.create(code='batch_'+token,name='Synthetic admin assignment',default_locale='en')
                locale=SiteLocale.objects.create(site=site,locale_code='en',label='English',enabled=True,is_default=True)
                team=SalesTeam.objects.create(site=site,code='batch_'+token,name='Synthetic team',enabled=True)
                users=[];clients=[]
                for index,role in enumerate((ROLE_SYSTEM_ADMIN,ROLE_SALES_MANAGER)):
                    user=get_user_model().objects.create_user(username=f'batch_admin_{token}_{index}',password='synthetic-only')
                    user.groups.add(Group.objects.get_or_create(name=GROUP_BY_ROLE[role])[0])
                    SalesTeamMember.objects.create(team=team,user=user,membership_role='manager' if index else 'member')
                    users.append(user)
                    client=Client(raise_request_exception=False);client.force_login(user);clients.append(client)
                admin,manager=users
                target=admin
                edited_user=manager
                if not target_is_admin:
                    target=get_user_model().objects.create_user(username=f'batch_target_{token}',password='synthetic-only')
                    target.groups.add(Group.objects.get(name=GROUP_BY_ROLE[ROLE_SALES_MANAGER]))
                    SalesTeamMember.objects.create(team=team,user=target,membership_role='manager')
                    edited_user=target
                form=LeadFormDefinition.objects.create(site=site,code='batch_'+token,name='Synthetic batch',capi_enabled=False)
                lead=LeadSubmission.objects.create(site=site,form=form,team=team,assignee=manager,
                    full_name='Synthetic assignment',submitted_at=timezone.now(),stage_updated_at=timezone.now())
                if action=='tasks':
                    record=Task.objects.create(site=site,submission=lead,team=team,owner_user=manager,
                        title='Synthetic task',due_at=timezone.now(),status='open')
                    route='task_bulk_assign_v2';module=task_views_v2
                    payload={'owner_user':target.pk,'items_json':json.dumps([{'id':record.pk,'version':task_version_token(record.updated_at)}])}
                else:
                    record=lead;route='lead_bulk_assign_v2';module=lead_views_v2
                    payload={'record_ids':[lead.pk],'assignee_id':target.pk}
                admin_payload={'role':ROLE_SALES_MANAGER,'teams':[team.pk],'is_active':'on','first_name':'Synthetic updated',
                    'last_name':'','email':'','new_password':'','confirm_password':'','version':system_user_version_token(edited_user)}
                staged=threading.Event();release=threading.Event();admin_started=threading.Event();metadata=[{},{}]
                original=module.current_actor_for_commit
                def held_authority(*args,**kwargs):
                    actor=original(*args,**kwargs)
                    staged.set()
                    if not release.wait(8): raise AssertionError('Synthetic assignment release timed out')
                    return actor
                def worker(index):
                    close_old_connections()
                    try:
                        with connection.cursor() as cursor:
                            cursor.execute("SET lock_timeout='5s'")
                            cursor.execute('SELECT pg_backend_pid()');metadata[index]['pid']=cursor.fetchone()[0]
                        if index==0: return clients[1].post(reverse('console:'+route),payload).status_code
                        admin_started.set()
                        return clients[0].post(reverse('console:system_user_edit',args=[edited_user.pk]),admin_payload).status_code
                    finally: close_old_connections()
                with patch.object(module,'default_site_locale',return_value=(site,locale)), \
                        patch.object(module,'current_actor_for_commit',side_effect=held_authority), \
                        ThreadPoolExecutor(max_workers=2) as pool:
                    batch=pool.submit(worker,0)
                    blocked=False
                    try:
                        self.assertTrue(staged.wait(5))
                        edit=pool.submit(worker,1)
                        self.assertTrue(admin_started.wait(5))
                        deadline=time.monotonic()+3
                        while time.monotonic()<deadline and not edit.done():
                            with connection.cursor() as cursor:
                                cursor.execute('SELECT cardinality(pg_blocking_pids(%s))',[metadata[1]['pid']])
                                blocked=bool(cursor.fetchone()[0])
                            if blocked: break
                            time.sleep(.01)
                    finally: release.set()
                    statuses=[batch.result(timeout=10),edit.result(timeout=10)]
                self.assertNotEqual(metadata[0]['pid'],metadata[1]['pid'])
                self.assertTrue(blocked,'Admin edit did not reach the intended user-row wait')
                self.assertEqual(statuses,[200,302])
                record.refresh_from_db();edited_user.refresh_from_db()
                self.assertEqual(record.owner_user_id if action=='tasks' else record.assignee_id,target.pk)
                self.assertEqual(edited_user.first_name,'Synthetic updated')
                self.assertEqual(AuditLog.objects.filter(actor_user=admin,action='console_user_updated').count(),1)
                self.assertEqual(Activity.objects.filter(submission=lead).count(),1)

    def test_reciprocal_manager_assignment_does_not_deadlock_on_actor_foreign_keys(self):
        from console import lead_views_v2
        token=uuid4().hex[:12]
        site=Site.objects.create(code='batch_'+token,name='Synthetic lock order',default_locale='en')
        locale=SiteLocale.objects.create(site=site,locale_code='en',label='English',enabled=True,is_default=True)
        team=SalesTeam.objects.create(site=site,code='batch_'+token,name='Synthetic team',enabled=True)
        group=Group.objects.get_or_create(name=GROUP_BY_ROLE[ROLE_SALES_MANAGER])[0]
        form=LeadFormDefinition.objects.create(site=site,code='batch_'+token,name='Synthetic reciprocal batch',capi_enabled=False)
        users=[];clients=[];leads=[]
        for index in range(2):
            user=get_user_model().objects.create_user(username=f'batch_lock_{token}_{index}',password='synthetic-only')
            user.groups.add(group);SalesTeamMember.objects.create(team=team,user=user,membership_role='manager')
            users.append(user)
            client=Client(raise_request_exception=False);client.force_login(user);clients.append(client)
            leads.append(LeadSubmission.objects.create(site=site,form=form,team=team,assignee=user,
                full_name='Synthetic reciprocal assignment',submitted_at=timezone.now(),stage_updated_at=timezone.now()))
        metadata=[{},{}]
        first_ready=threading.Event();release_first=threading.Event();second_actor_locked=threading.Event()
        original=lead_views_v2.current_actor_for_commit
        def held_authority(*args,**kwargs):
            actor=original(*args,**kwargs)
            if actor.pk==users[0].pk:
                first_ready.set()
                if not release_first.wait(8): raise AssertionError('Synthetic first write release timed out')
            return actor
        def worker(index):
            close_old_connections()
            def observe(execute,sql,params,many,context):
                if index==1 and sql.startswith('SELECT') and '"auth_user"' in sql and ' FOR ' in sql:
                    second_actor_locked.set()
                return execute(sql,params,many,context)
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout='5s'")
                    cursor.execute('SELECT pg_backend_pid()');metadata[index]['pid']=cursor.fetchone()[0]
                with connection.execute_wrapper(observe):
                    return clients[index].post(reverse('console:lead_bulk_assign_v2'),
                        {'record_ids':[leads[index].pk],'assignee_id':users[1-index].pk}).status_code
            finally: close_old_connections()
        with patch.object(lead_views_v2,'default_site_locale',return_value=(site,locale)), \
                patch.object(lead_views_v2,'current_actor_for_commit',side_effect=held_authority), \
                ThreadPoolExecutor(max_workers=2) as pool:
            first=pool.submit(worker,0)
            self.assertTrue(first_ready.wait(5))
            second=pool.submit(worker,1)
            blocked=False
            try:
                self.assertTrue(second_actor_locked.wait(5))
                deadline=time.monotonic()+3
                while time.monotonic()<deadline and not second.done():
                    with connection.cursor() as cursor:
                        cursor.execute('SELECT cardinality(pg_blocking_pids(%s))',[metadata[1]['pid']])
                        blocked=bool(cursor.fetchone()[0])
                    if blocked: break
                    time.sleep(.01)
            finally: release_first.set()
            statuses=[first.result(timeout=10),second.result(timeout=10)]
        self.assertNotEqual(metadata[0]['pid'],metadata[1]['pid'])
        self.assertTrue(blocked,'Second request did not reach the intended authority lock')
        self.assertEqual(statuses,[200,200])
        for index,lead in enumerate(leads):
            lead.refresh_from_db();self.assertEqual(lead.assignee_id,users[1-index].pk)
        self.assertEqual(AuditLog.objects.filter(actor_user_id__in=[user.pk for user in users],action='lead_assignment_v2').count(),2)
