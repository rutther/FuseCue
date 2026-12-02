import json

from django.core.management.base import BaseCommand, CommandError

from pluginhost.candidate_steps import executor_lease, run_candidate_step


class Command(BaseCommand):
    help = 'Installer-only new-process migration and health protocol; never called by a web request.'

    def add_arguments(self, parser):
        parser.add_argument('--generation', type=int, required=True)
        parser.add_argument('--step', choices=['plan', 'migrate', 'health'], required=True)

    def handle(self, *args, **options):
        try:
            result = run_candidate_step(executor_lease(), options['generation'], options['step'])
        except Exception:
            # Tracebacks/output may contain plugin-provided data. The parent
            # records a bounded phase-specific code, not arbitrary stderr.
            raise CommandError('candidate_step_failed') from None
        self.stdout.write(json.dumps({'protocol': 1, 'ok': True, 'generation': options['generation'],
                                     'step': options['step'], **result}))
