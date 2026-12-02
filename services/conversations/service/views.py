from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from identity.models import Membership


@never_cache
@require_GET
def entry(request):
    return redirect('workspace_list')


@never_cache
@login_required
def workspace_list(request):
    memberships = Membership.objects.select_related('workspace').filter(
        user=request.user, enabled=True, workspace__enabled=True).order_by('workspace__name')
    return render(request, 'service/workspaces.html', {'memberships': memberships})
