"""Meta website event time gate; never refresh an event to make it deliverable.

Server event contract: https://developers.facebook.com/docs/marketing-api/conversions-api/parameters/server-event
"""
from django.utils import timezone


def meta_event_time_error(payload, *, now=None, browser_mirrored=False):
    value = payload.get('event_time') if isinstance(payload, dict) else None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return 'Meta事件时间缺失或无效；未发送，保留原记录。'
    age = int((now or timezone.now()).timestamp()) - value
    if age < 0:
        return 'Meta事件时间晚于当前时间；未发送，保留原记录。'
    if age > 7 * 24 * 60 * 60:
        return 'Meta事件已超过7天接收时限；未发送，保留原始时间和记录，不自动补发。'
    # A 7-day acceptance limit is not a 48-hour cross-channel dedupe guarantee.
    # Use occurrence time conservatively because Meta browser receipt is unknown.
    if browser_mirrored and age >= 48 * 60 * 60:
        return '网站双端事件已达到48小时去重窗口；为避免重复计数未自动补发，保留原始记录待核对。'
    return ''


def meta_outbox_time_error(event, lead):
    payload = event.payload_json
    mirrored = (event.stage_key == 'submitted' and isinstance(payload, dict)
                and payload.get('action_source') == 'website'
                and bool((lead.identifiers_json or {}).get('client_event_id')))
    return meta_event_time_error(payload, browser_mirrored=mirrored)
