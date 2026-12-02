from django.apps import AppConfig


class ConversationConnectorConfig(AppConfig):
    name = 'siteos_conversation_connector'
    default_auto_field = 'django.db.models.BigAutoField'
    verbose_name = '会话服务连接'

    def get_plugin_definition(self):
        from pluginhost.sdk import PluginDefinition, Route
        from . import views
        return PluginDefinition('siteos.conversations.connector', routes=(
            Route('inbox', '', views.inbox, 'conversations.read', execution='service'),
            Route('connections', 'connections/', views.connections, 'connections.use', execution='service'),
            Route('create', 'connections/new/', views.create, 'connections.manage', methods=('GET', 'POST'), execution='service'),
            Route('connection', 'connections/<uuid:connection_id>/', views.connection, 'connections.use', methods=('GET', 'POST'), execution='service'),
            Route('callback', 'connections/<uuid:connection_id>/callback/', views.callback, 'connections.use', execution='service'),
            Route('command', 'connections/<uuid:connection_id>/threads/<int:conversation_id>/command/', views.command,
                  'conversations.read', methods=('POST',), execution='service'),
            Route('panel', 'panel/', views.panel, 'panels.read', execution='service'),
        ))
