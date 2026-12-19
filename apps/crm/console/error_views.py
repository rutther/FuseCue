from __future__ import annotations

from django.shortcuts import render

from .access import user_role_keys


def permission_denied(request, exception=None):
    """Render a recoverable, non-disclosing denial for authenticated operators."""

    authenticated = bool(getattr(request.user, 'is_authenticated', False))
    has_console_role = authenticated and bool(user_role_keys(request.user))
    response = render(
        request,
        'console/permission_denied.html',
        {
            'authenticated': authenticated,
            'has_console_role': has_console_role,
            'account_name': request.user.get_username() if authenticated else '',
        },
        status=403,
    )
    response['Cache-Control'] = 'private, no-store, max-age=0'
    response['Pragma'] = 'no-cache'
    return response
