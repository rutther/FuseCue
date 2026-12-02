from __future__ import annotations

import hashlib
import json
from typing import Any
from urllib.parse import urlsplit

from django.conf import settings
from django.db import DatabaseError, transaction

from sitecore.models import MediaAsset, Site


CONSOLE_BRANDING_KEY = 'console_branding'
DEFAULT_CONSOLE_BRAND = {
    'subtitle': '获客与销售运营',
    'logo_asset_id': None,
    'logo_url': '/static/console/vorntekLogo.png',
    'home_url': '/admin/workbench/',
}
FIELD_LIMITS = {
    'name': 40,
    'subtitle': 80,
    'browser_title': 80,
    'home_url': 255,
}


class ConsoleBrandingConflict(Exception):
    """Raised when a stale settings form attempts to overwrite a newer value."""


def is_internal_admin_path(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    value = value.strip()
    if not value or len(value) > FIELD_LIMITS['home_url']:
        return False
    if any(ord(char) < 32 for char in value) or '\\' in value:
        return False
    parsed = urlsplit(value)
    return value.startswith('/') and not value.startswith('//') and not parsed.scheme and not parsed.netloc


def _clean_text(value: Any, field: str) -> str:
    if field == 'name':
        fallback = settings.VORNTEK_BRAND_NAME
    elif field == 'browser_title':
        fallback = f'{settings.VORNTEK_BRAND_NAME} 后台'
    else:
        fallback = DEFAULT_CONSOLE_BRAND[field]
    if not isinstance(value, str):
        return fallback
    value = value.strip()
    if not value or len(value) > FIELD_LIMITS[field]:
        return fallback
    return value


def _stored_values(site: Site | None) -> dict[str, Any]:
    config = site.config_json if site is not None and isinstance(site.config_json, dict) else {}
    stored = config.get(CONSOLE_BRANDING_KEY, {})
    stored = stored if isinstance(stored, dict) else {}
    logo_asset_id = stored.get('logo_asset_id')
    if isinstance(logo_asset_id, bool) or not isinstance(logo_asset_id, int) or logo_asset_id <= 0:
        logo_asset_id = None
    home_url = stored.get('home_url')
    return {
        'name': _clean_text(stored.get('name'), 'name'),
        'subtitle': _clean_text(stored.get('subtitle'), 'subtitle'),
        'browser_title': _clean_text(stored.get('browser_title'), 'browser_title'),
        'logo_asset_id': logo_asset_id,
        'home_url': home_url.strip() if is_internal_admin_path(home_url) else DEFAULT_CONSOLE_BRAND['home_url'],
    }


def _version(values: dict[str, Any]) -> str:
    payload = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _resolve_logo(site: Site | None, logo_asset_id: int | None) -> tuple[int | None, str]:
    if site is None or logo_asset_id is None:
        return None, DEFAULT_CONSOLE_BRAND['logo_url']
    asset = (
        MediaAsset.objects.filter(
            pk=logo_asset_id,
            site=site,
            asset_type='image',
            status='active',
        )
        .only('id', 'public_path')
        .first()
    )
    if asset is None or not asset.public_path or not is_internal_admin_path(str(asset.public_path)):
        return None, DEFAULT_CONSOLE_BRAND['logo_url']
    return asset.pk, str(asset.public_path)


def load_console_brand(*, site: Site | None = None) -> dict[str, Any]:
    try:
        if site is None:
            site = Site.objects.filter(code='siteos_demo', enabled=True).first()
        values = _stored_values(site)
        logo_asset_id, logo_url = _resolve_logo(site, values['logo_asset_id'])
    except DatabaseError:
        values = _stored_values(None)
        logo_asset_id, logo_url = None, DEFAULT_CONSOLE_BRAND['logo_url']

    resolved = dict(values)
    resolved['logo_asset_id'] = logo_asset_id
    resolved['logo_url'] = logo_url
    resolved['version'] = _version({key: resolved[key] for key in (
        'name', 'subtitle', 'browser_title', 'logo_asset_id', 'home_url'
    )})
    return resolved


def _validated_values(site: Site, values: dict[str, Any]) -> dict[str, Any]:
    cleaned = {
        'name': _clean_text(values.get('name'), 'name'),
        'subtitle': _clean_text(values.get('subtitle'), 'subtitle'),
        'browser_title': _clean_text(values.get('browser_title'), 'browser_title'),
        'home_url': str(values.get('home_url') or '').strip(),
        'logo_asset_id': values.get('logo_asset_id'),
    }
    if not is_internal_admin_path(cleaned['home_url']):
        raise ValueError('home_url must be an internal path')
    logo_id = cleaned['logo_asset_id']
    if logo_id in ('', None):
        cleaned['logo_asset_id'] = None
    else:
        try:
            logo_id = int(logo_id)
        except (TypeError, ValueError) as exc:
            raise ValueError('logo_asset_id must be a site image') from exc
        if not MediaAsset.objects.filter(
            pk=logo_id, site=site, asset_type='image', status='active'
        ).exists():
            raise ValueError('logo_asset_id must be a site image')
        cleaned['logo_asset_id'] = logo_id
    return cleaned


@transaction.atomic
def save_console_brand(
    *,
    site: Site,
    expected_version: str,
    values: dict[str, Any],
) -> dict[str, Any]:
    locked_site = Site.objects.select_for_update().get(pk=site.pk)
    current = load_console_brand(site=locked_site)
    if expected_version != current['version']:
        raise ConsoleBrandingConflict('console branding has changed')

    cleaned = _validated_values(locked_site, values)
    config = dict(locked_site.config_json) if isinstance(locked_site.config_json, dict) else {}
    config[CONSOLE_BRANDING_KEY] = cleaned
    locked_site.config_json = config
    locked_site.save(update_fields=['config_json', 'updated_at'])
    site.config_json = locked_site.config_json
    site.updated_at = locked_site.updated_at
    return load_console_brand(site=locked_site)
