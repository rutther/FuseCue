"""Bearer-only API boundary; never treats a header user ID as identity."""
import re
from django.contrib.auth.models import AnonymousUser
from django.http import JsonResponse
from oauth2_provider.oauth2_backends import get_oauthlib_core


def failure(code, status):
    response = JsonResponse({'error': {'code': code, 'detail': 'API授权无效，请重新连接。'}}, status=status)
    response['Cache-Control'] = 'no-store'
    response['WWW-Authenticate'] = 'Bearer error="' + code + '"'
    return response


class ServiceBearerMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.path.startswith('/api/v1/'):
            return self.get_response(request)
        if 'access_token' in request.GET:
            return failure('invalid_request', 400)
        header = request.headers.get('Authorization')
        if header is None:
            return self.get_response(request)
        if not re.fullmatch(r'Bearer [A-Za-z0-9._~+/-]{1,4096}=*', header, re.IGNORECASE):
            return failure('invalid_token', 401)
        try:
            valid, identity = get_oauthlib_core().verify_request(request, scopes=[])
        except (ValueError, TypeError):
            return failure('invalid_token', 401)
        if not valid:
            return failure('invalid_token', 401)
        request.service_oauth = identity
        request.user = identity.user if identity.user is not None else AnonymousUser()
        # This request's sole credential is a verified protocol Bearer, not a
        # browser Cookie. Unverified and Cookie-only requests never reach this.
        request._dont_enforce_csrf_checks = True
        return self.get_response(request)
