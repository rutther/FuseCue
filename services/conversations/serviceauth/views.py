from django.db import transaction
from django.http import JsonResponse
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.cache import never_cache
from urllib.parse import urlsplit
from oauth2_provider import views as provider
from oauth2_provider.views import AuthorizationView, TokenView
from .config import resource_uri


class ConfiguredProviderMixin:
    def dispatch(self, request, *args, **kwargs):
        try:
            expected = urlsplit(resource_uri())
        except ValueError:
            return JsonResponse({'error': 'temporarily_unavailable'}, status=503)
        actual = urlsplit(request.build_absolute_uri('/'))
        def origin(value):
            return (value.scheme, value.hostname, value.port or (443 if value.scheme == 'https' else 80))
        if origin(actual) != origin(expected):
            return JsonResponse({'error': 'invalid_request'}, status=400)
        return super().dispatch(request, *args, **kwargs)


class ServiceAuthorizationView(ConfiguredProviderMixin, AuthorizationView):
    pass


@method_decorator(transaction.atomic, name='dispatch')
@method_decorator(csrf_exempt, name='dispatch')
class ServiceTokenView(ConfiguredProviderMixin, TokenView):
    pass


@method_decorator(csrf_exempt, name='dispatch')
@method_decorator(never_cache, name='dispatch')
class ServiceUserInfoView(ConfiguredProviderMixin, provider.UserInfoView):
    pass


@method_decorator(csrf_exempt, name='dispatch')
@method_decorator(never_cache, name='dispatch')
class ServiceRevokeView(ConfiguredProviderMixin, provider.RevokeTokenView):
    pass


class ServiceDiscoveryView(ConfiguredProviderMixin, provider.ConnectDiscoveryInfoView):
    def get(self, request, *args, **kwargs):
        response = super().get(request, *args, **kwargs)
        if response.status_code == 200:
            import json
            content = json.loads(response.content)
            content['id_token_signing_alg_values_supported'] = ['RS256']
            return JsonResponse(content)
        return response


class ServiceServerMetadataView(ConfiguredProviderMixin, provider.OAuthServerMetadataView):
    pass


class ServiceResourceMetadataView(ConfiguredProviderMixin, provider.OAuthProtectedResourceMetadataView):
    pass
