"""No dynamic registration, device/password flow or self-service client admin."""
from django.urls import path
from oauth2_provider import views
from .views import (ServiceAuthorizationView, ServiceTokenView, ServiceUserInfoView,
    ServiceRevokeView, ServiceDiscoveryView, ServiceServerMetadataView, ServiceResourceMetadataView)

app_name = 'oauth2_provider'
urlpatterns = [path('authorize/', ServiceAuthorizationView.as_view(), name='authorize'),
    path('token/', ServiceTokenView.as_view(), name='token'),
    path('revoke_token/', ServiceRevokeView.as_view(), name='revoke-token'),
    path('.well-known/openid-configuration', ServiceDiscoveryView.as_view(), name='oidc-connect-discovery-info'),
    path('.well-known/jwks.json', views.JwksInfoView.as_view(), name='jwks-info'),
    path('userinfo/', ServiceUserInfoView.as_view(), name='user-info'),
    path('.well-known/oauth-authorization-server', ServiceServerMetadataView.as_view(), name='oauth-server-metadata'),
    path('.well-known/oauth-protected-resource', ServiceResourceMetadataView.as_view(), name='oauth-resource-metadata')]
