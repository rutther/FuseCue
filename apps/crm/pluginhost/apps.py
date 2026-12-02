from django.apps import AppConfig


class PluginHostConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'pluginhost'
    verbose_name = '插件宿主'

    def ready(self):
        from .sdk import registry
        registry()
        from .service_install import authority  # noqa: F401 - logout revocation receiver
