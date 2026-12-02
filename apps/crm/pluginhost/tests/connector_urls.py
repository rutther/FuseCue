from django.urls import path, include
from pluginhost.sdk import guarded_route
from siteos_conversation_connector.apps import ConversationConnectorConfig
from django.apps import apps
from django.http import HttpResponse
from pluginhost.service_install.urls import urlpatterns as service_install_patterns
from pluginhost.service_install.authority_views import MaintenanceLogoutView

definition = apps.get_app_config('siteos_conversation_connector').get_plugin_definition()
routes = [path(route.path, guarded_route(definition.plugin_id, route), name=route.name) for route in definition.routes]
urlpatterns = [path('admin/plugins/' + definition.plugin_id + '/sites/<int:site_id>/',
    include(([path('', include((routes, definition.plugin_id), namespace=definition.plugin_id))], 'plugin_admin'), namespace='plugin_admin'))]
urlpatterns += [path('admin/logout/',MaintenanceLogoutView.as_view(next_page='/admin/login/'))]
urlpatterns += [path('admin/',include(([*service_install_patterns,
    path('system/plugins/',lambda request:HttpResponse('Source fixture manager backlink'),name='system_plugins')],
    'console'),namespace='console'))]
