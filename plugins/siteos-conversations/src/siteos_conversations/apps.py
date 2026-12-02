from django.apps import AppConfig


class ConversationsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'siteos_conversations'
    verbose_name = '会话核心'

    def get_plugin_definition(self):
        from pluginhost.sdk import Capability, PluginDefinition, Route
        from . import api, configuration, views
        return PluginDefinition('siteos.conversations', routes=(
            Route('inbox', '', views.inbox, 'conversations.read'),
            Route('accounts', 'accounts/', views.accounts, 'conversations.manage'),
            Route('teams', 'teams/', views.teams, 'conversations.manage', methods=('GET', 'POST')),
            Route('runtime', 'runtime/', views.runtime, 'conversations.manage'),
            Route('command', 'threads/<int:conversation_id>/command/', views.command, 'conversations.read', methods=('POST',)),
        ), capabilities=(Capability('conversations.commands.v1', api.commands),
                         Capability('conversations.configuration.v1', configuration.commands)))
