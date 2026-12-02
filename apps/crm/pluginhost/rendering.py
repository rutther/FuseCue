"""Host-owned adapter to the one canonical console shell.

Business packages use this public helper instead of importing console internals.
All package assets are served from the verified immutable installed artifact.
"""
from .assets import asset_url


def render_page(request, *, context, route_name, title, template, values=None, styles=(), scripts=()):
    from console.views import render_form_console
    if getattr(request, 'plugin_context', None) is not context:
        raise ValueError('页面需要当前SDK请求上下文。')
    extra = dict(values or {})
    extra.update(hide_toolrows=True, hide_topbar_center=True,
                 plugin_stylesheets=[asset_url(context, value) for value in styles],
                 plugin_scripts=[asset_url(context, value) for value in scripts])
    return render_form_console(request, section_key='plugin_admin:' + context.plugin_id + ':' + route_name,
                page_payload={'title': title, 'pageType': 'workspace'}, workspace_template=template,
                extra_context=extra)
