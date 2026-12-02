from django.conf import settings

from .branding import load_console_brand


def brand_context(request):
    if not request.path.startswith('/admin/'):
        return {'brand_name': settings.VORNTEK_BRAND_NAME}
    brand = load_console_brand()
    return {'console_brand': brand, 'brand_name': brand['name']}
