"""Supply absolute request URIs consistently, including standard UserInfo.

DOT 3.4.1 normalizes verify_request but its UserInfo path still receives a
relative URI. Resource/audience validation must see the actual origin there too.
All parsing and protocol responses remain in the upstream core.
"""
from oauth2_provider.oauth2_backends import OAuthLibCore


class ServiceOAuthCore(OAuthLibCore):
    def _extract_params(self, request):
        uri, method, body, headers = super()._extract_params(request)
        return request.build_absolute_uri(uri), method, body, headers
