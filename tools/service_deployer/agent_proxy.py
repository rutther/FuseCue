"""Installer-web adapters over the agent's bounded public control contract."""
from dataclasses import asdict, dataclass
from pathlib import Path
from .storage import StorageSnapshot


@dataclass(frozen=True)
class CatalogRelease:
    digest: str
    version: str
    root: Path
    required_bytes: int


class RemoteStorage:
    def __init__(self, client, catalog):
        self.client = client
        self.target_instance = catalog['instance_id']
        self.roots = {key: Path(value) for key, value in catalog['roots'].items()}

    def inventory(self):
        return tuple(StorageSnapshot(**value) for value in self.client.call('inventory', {}))

    def discover(self, target_id):
        for row in self.inventory():
            if row.target_id == target_id:
                return row
        raise ValueError('存储目标不在代理批准的范围。')

    def preflight(self, snapshot, *, required_bytes):
        return StorageSnapshot(**self.client.call('preflight', {'snapshot': asdict(snapshot), 'required_bytes': required_bytes}))


class RemoteOperations:
    def __init__(self, client):
        self.client = client

    def get(self, operation_id):
        return self.client.call('operation', {'id': operation_id})

    def completed(self):
        # Re-read the live controller, rather than retaining its startup catalog.
        return self.client.call('catalog', {}).get('completed_installation')

    def active(self):
        return self.client.call('catalog',{}).get('active_installation')


class RemoteCoordinator:
    def __init__(self, client, catalog):
        self.client = client
        self.releases = {row['digest']: CatalogRelease(row['digest'], row['version'], Path(row['root']), row['required_bytes'])
                         for row in catalog['releases']}

    def queue(self, request_key, plan, initialization):
        return self.client.call('queue', {'request_key': request_key, 'plan': plan, 'initialization': initialization})
