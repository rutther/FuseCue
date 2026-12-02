from django.http import JsonResponse
from django.urls import path, include
from django.contrib.auth.views import LoginView, LogoutView
from .views import entry, workspace_list
from .readiness import ready
from . import workspace
from . import rest
from . import media_http
from .channel_webhooks import webhook
from .openapi import document


def live(request):
    return JsonResponse({'status': 'alive'})


urlpatterns = [path('', entry, name='entry'),
               path('webhooks/whatsapp/<uuid:account_key>/<int:binding_id>/', webhook, name='whatsapp_webhook'),
               path('health/live', live),
               path('health/ready', ready),
               path('login/', LoginView.as_view(template_name='service/login.html'), name='login'),
               path('logout/', LogoutView.as_view(), name='logout'),
               path('app/', workspace_list, name='workspace_list'),
               path('app/workspaces/<int:site_id>/', include((workspace.urlpatterns, 'conversations'), namespace='conversations')),
               path('assets/<str:filename>', workspace.asset, name='conversation_asset')]
urlpatterns += [path('api/v1/workspaces/', rest.workspaces),
                path('api/v1/identity/', rest.installation_identity),
                path('api/v1/openapi.json', document),
                path('api/v1/workspaces/<int:site_id>/', include(rest.urlpatterns))]
urlpatterns += [path('api/v1/workspaces/<int:site_id>/', include(media_http.urlpatterns))]
urlpatterns += [path('oauth/', include('serviceauth.urls'))]
from serviceauth.views import ServiceServerMetadataView, ServiceResourceMetadataView
urlpatterns += [path('.well-known/oauth-authorization-server/oauth', ServiceServerMetadataView.as_view()),
                path('.well-known/oauth-protected-resource/api/v1/', ServiceResourceMetadataView.as_view())]
