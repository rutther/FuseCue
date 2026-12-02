"""Exercise the optional rule owner in the disposable PostgreSQL HTTP acceptance DB."""
import os
from datetime import timedelta
from pathlib import Path
import sys
from uuid import uuid4
import django
from django.conf import settings
from django.core import mail
from django.core.management import call_command
from django.db import connection
from django.test import Client, override_settings
from django.utils import timezone


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'apps' / 'crm'))
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'siteos_admin.settings')
    django.setup()
    database = connection.settings_dict
    if (connection.vendor != 'postgresql' or database['NAME'] != 'newcrown_http_test'
            or database['HOST'] != '127.0.0.1' or settings.NEWCROWN_ALLOW_EXTERNAL_IO
            or settings.EMAIL_BACKEND != 'django.core.mail.backends.locmem.EmailBackend'):
        raise RuntimeError('Requires the isolated HTTP acceptance database and memory mail backend.')
    from django.contrib.auth import get_user_model
    from leads.models import LeadFormDefinition, LeadSubmission
    from leads.notification_attempts import claim_notification
    from leads.rule_mail import process_mail
    from leads.rule_models import EmailRule, LeadCreated, RuleDelivery

    form = LeadFormDefinition.objects.get(site__code='siteos_demo', code='project-inquiry')
    call_command('enable_lead_rule_mail', site=form.site.code)
    rules = EmailRule.objects.filter(site=form.site)
    assert rules.count() == 2 and not rules.filter(enabled=True).exists()
    rules.filter(kind='new').update(enabled=True, recipients='sales@example.invalid')
    client = Client(HTTP_HOST='127.0.0.1')
    client.force_login(get_user_model().objects.get(username='local-admin'))
    assert client.get('/admin/system/email/').status_code == 200
    response = Client(HTTP_HOST='127.0.0.1').post(
        '/admin/api/leads/forms/project-inquiry/submit/',
        {'full_name': 'Synthetic mail check', 'company': 'QA company',
         'country': 'Ghana', 'email': 'synthetic-rule@example.test',
         'message': 'Synthetic form submission for rule mail verification.',
         'source_url': 'https://local-website.test/contact/', 'client_event_id': str(uuid4()),
         'form_started_at': (timezone.now() - timedelta(seconds=8)).isoformat(),
         'consent': {'contact': True, 'privacy_notice': True}},
        content_type='application/json', HTTP_ORIGIN='https://local-website.test',
    )
    assert response.status_code == 200 and response.json()['ok'], response.content[:512]
    lead = LeadSubmission.objects.get(pk=response.json()['submission_id'], site=form.site)
    assert LeadCreated.objects.filter(submission=lead).exists()
    assert claim_notification(lead.pk, 'initial') is None
    process_mail()
    assert not RuleDelivery.objects.filter(submission=lead).exists()
    with override_settings(NEWCROWN_ALLOW_EXTERNAL_IO=True):
        process_mail()
        process_mail()
    delivery = RuleDelivery.objects.get(submission=lead)
    assert delivery.status == 'accepted' and len(mail.outbox) == 1
    assert mail.outbox[0].to == ['sales@example.invalid']
    LeadSubmission.objects.filter(pk=lead.pk).update(config_json={'privacy_deleted': True})
    delivery.refresh_from_db()
    assert delivery.subject == '' and delivery.body == ''
    print('Rule mail owner, trigger, single handoff and privacy redaction passed')


if __name__ == '__main__':
    main()
