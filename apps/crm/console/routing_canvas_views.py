from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .flow_workspace_views import _scope


@login_required
@require_GET
@never_cache
def routing_canvas(request):
    _scope(request)
    return redirect(reverse('console:marketing_guided_loop') + '#/loops?view=relations')
