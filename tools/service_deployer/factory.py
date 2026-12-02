"""Trusted deployment-side backend selection, never populated from HTTP input."""
from .coordinator import InstallCoordinator
from .secrets_store import DeploymentSecrets
from .process_backend import ProcessServiceBackend
from .postgres_backend import PostgresDatabaseBackend
from .managed_backend import ManagedServiceBackend


def coordinator_for(store, storage, releases, key, targets, *, capacity=None):
    vault = DeploymentSecrets(store, key)
    def backend(operation, initialization):
        config = targets[operation['plan']['database_connection']]
        if config.get('kind') == 'managed':
            return ManagedServiceBackend(storage=storage, vault=vault, control_root=store.root,
                initialization=initialization, **{name: config[name] for name in (
                    'postgres_image', 'service_image', 'postgres_uid', 'postgres_gid', 'service_environment')},
                **{name: config[name] for name in ('python', 'extra_labels', 'register_resource', 'runner', 'image_contract', 'network_policy') if name in config})
        if config.get('kind') == 'provisioned':
            return PostgresDatabaseBackend(admin_connection=config['admin'], cluster_id=operation['plan']['database_connection'],
                        vault=vault, service_environment=config['service'], initialization=initialization,storage=storage)
        return ProcessServiceBackend(runtime_environment=config['runtime'], migration_environment=config['migration'],
                                     initialization=initialization,vault=vault,storage=storage)
    ledger,budgets=None,None
    if capacity is not None:
        from .capacity import configured_capacity
        ledger,budgets=configured_capacity(capacity,targets)
    return InstallCoordinator(store, storage, releases, key, backend,capacity=ledger,capacity_budgets=budgets)
