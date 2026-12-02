"""Deployment-private daily policy for the existing backup queue."""
from datetime import date, datetime, time, timedelta, timezone
import hmac
import json
from pathlib import Path
import re

from .control_files import file_bytes
from .state import InstallConflict


class ScheduledBackup:
    def __init__(self, agent, path):
        self.agent = agent
        self.path = Path(path)
        self.instance = agent.coordinator.storage.target_instance
        self._last_report = None

    def _policy(self):
        data = json.loads(file_bytes(self.path, private=True, limit=2048))
        if (not isinstance(data, dict) or set(data) != {'schema_version', 'instance_id', 'utc_time', 'starts_on_utc'}
                or type(data['schema_version']) is not int or data['schema_version'] != 1
                or data['instance_id'] != self.instance
                or not isinstance(data['utc_time'], str) or not re.fullmatch('[0-9]{2}:[0-9]{2}', data['utc_time'])
                or not isinstance(data['starts_on_utc'], str)
                or not re.fullmatch('[0-9]{4}-[0-9]{2}-[0-9]{2}', data['starts_on_utc'])):
            raise ValueError('Invalid scheduled backup policy')
        return time.fromisoformat(data['utc_time']), date.fromisoformat(data['starts_on_utc'])

    def _report(self, status, **details):
        report = {'scheduled_backup': status, **details}
        if report == self._last_report:
            return None
        self._last_report = report
        return report

    def check(self, now):
        try:
            hour, first_day = self._policy()
        except FileNotFoundError:
            self._last_report = None
            return None
        except (OSError, ValueError):
            return self._report('invalid_policy')
        now = now.astimezone(timezone.utc)
        slot = datetime.combine(now.date(), hour, tzinfo=timezone.utc)
        if slot > now:
            slot -= timedelta(days=1)
        if slot.date() < first_day:
            return None

        day = slot.date().isoformat()
        key = 'scheduled-backup-' + day
        actor = b'backup-schedule-actor-v1\0' + self.instance.encode()
        session = b'backup-schedule-slot-v1\0' + self.instance.encode() + b'\0' + day.encode()
        binding = {'actor_digest': hmac.digest(self.agent.coordinator.key, actor, 'sha256').hex(),
                   'session_digest': hmac.digest(self.agent.coordinator.key, session, 'sha256').hex()}
        stamp = slot.isoformat()
        try:
            queue = self.agent.backup_requests
            row = queue.by_key(key, **binding)
            if row is None:
                installation = self.agent.store.completed()
                if installation is None or not queue.capability(installation['id'])['supported']:
                    return self._report('deferred', slot_utc=stamp)
                row = queue.submit(key, installation['id'], **binding)
            return self._report(row['status'], slot_utc=stamp, operation_id=row['id'])
        except InstallConflict:
            return self._report('deferred', slot_utc=stamp)
        except Exception:
            # The next check reads the same request key before it can submit.
            # The existing agent must remain available even if scheduling fails.
            return self._report('unavailable', slot_utc=stamp)
