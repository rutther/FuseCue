"""Public upgrade peer only: no native execution or service database access."""
from .client import ControlClient,InstallationUnavailable
from .upgrade_ui_protocol import UpgradePeer,cleanup_available,retry_available
from .compensation_ui_protocol import CompensationPeer,feature_available
from pluginhost.deployment_protocol import restore_reference


def review_available(catalog):
    feature=catalog.get('application_upgrade_review_control')
    return (isinstance(feature,dict) and feature.get('protocol')==1
        and feature.get('asynchronous') is True and feature.get('configured') is True)


class UpgradeClient(ControlClient):
    @staticmethod
    def _installation_matches(catalog,installation):
        installed=catalog.get('completed_installation')
        if installed is not None:return installed['id']==installation
        reference=restore_reference((catalog.get('restore_control') or {}).get('reference'))
        return reference is not None and reference['installation_id']==installation

    def peer(self,deployment,installation):
        catalog=self.catalog()
        if not self._installation_matches(catalog,installation) or not review_available(catalog):
            raise InstallationUnavailable('当前部署代理尚未开放原升级核对。')
        recovery=catalog.get('application_upgrade_recovery_control',{})
        recovery_enabled=(isinstance(recovery,dict) and recovery.get('protocol')==1
            and recovery.get('asynchronous') is True and recovery.get('configured') is True)
        return UpgradePeer(self._call,deployment,enabled=True,recovery_enabled=recovery_enabled,
            cleanup_enabled=cleanup_available(catalog),retry_enabled=retry_available(catalog))

    def compensation_peer(self,deployment,original,installation):
        catalog=self.catalog()
        if not self._installation_matches(catalog,installation):
            raise InstallationUnavailable('当前目标没有对应的已安装或批准还原来源。')
        return CompensationPeer(self._call,deployment,original,enabled=feature_available(catalog))
