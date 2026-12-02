"""Activate a previously reviewed article version in a private, site-owned store."""
from django.core.exceptions import PermissionDenied

from sitecore.models import Release

from .access import ROLE_SYSTEM_ADMIN, user_role_keys
from .article_delivery import ArticleDeliveryError, snapshot_cms_articles
from .article_preview import article_preview_target
from .article_release_store import ArticleReleaseStore


def isolated_store(site, *, initialize=False):
    preview_root, _ = article_preview_target(site)
    root = preview_root / 'isolated-review'
    if initialize:
        return ArticleReleaseStore.initialize(root, site_code=site.code, preview=True)
    return ArticleReleaseStore(root, site_code=site.code, preview=True)


def activate_isolated_articles(*, user, site, record_id, expected, rollback):
    if ROLE_SYSTEM_ADMIN not in user_role_keys(user):
        raise PermissionDenied
    record = Release.objects.filter(pk=record_id, site=site, status='built').first()
    if record is None:
        raise ArticleDeliveryError('reviewed_preview_missing')
    reviewed = record.snapshot_manifest
    if reviewed.get('kind') != 'articlePreview' or reviewed.get('scope') != 'sitePublished':
        raise ArticleDeliveryError('whole_site_preview_required')
    if rollback:
        return isolated_store(site).activate(reviewed['version'], expected=expected)
    _, origin = article_preview_target(site)
    snapshot = snapshot_cms_articles(site=site, public_origin=origin)
    if snapshot['releaseSha256'] != reviewed.get('sourceVersion'):
        raise ArticleDeliveryError('content_changed_since_preview')
    if snapshot['missingTranslations']:
        raise ArticleDeliveryError('translations_not_ready')
    store = isolated_store(site, initialize=True)
    version = store.stage(snapshot)
    if version != reviewed.get('version'):
        raise ArticleDeliveryError('renderer_changed_since_preview')
    return store.activate(version, expected=expected)
