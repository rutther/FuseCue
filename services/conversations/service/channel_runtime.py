"""Fixed V1 WhatsApp adapters over the installed, host-independent protocol package."""
from django.core.exceptions import PermissionDenied, ValidationError
from siteos_conversations.delivery import DeliveryRejected
from siteos_whatsapp.types import WhatsAppCloudError
from .channel_credentials import resolve


def client_for(binding):
    provider = binding.connection.provider
    values = resolve(binding.account.inbox.site_id, provider, binding.credential_ref)
    if provider == 'meta':
        from siteos_whatsapp.graph import GraphWhatsAppCloudClient
        return GraphWhatsAppCloudClient(token=values['token'], phone_number_id=binding.provider_scope,
            api_version=binding.configuration.get('api_version', ''), timeout=20)
    if provider == 'ycloud':
        from siteos_whatsapp.ycloud import YCloudWhatsAppClient
        return YCloudWhatsAppClient(api_key=values['api_key'], business_phone_e164=binding.provider_scope, timeout=20)
    raise ValidationError('此发行版本没有安装该服务商适配器。')


def send(binding, payload, idempotency_key):
    payload = dict(payload)
    reference = payload.pop('_siteos_delivery_reference', None)
    if reference is not None and (not isinstance(reference, str) or not 1 <= len(reference) <= 200):
        raise DeliveryRejected('发送尝试关联无效，消息尚未发出。')
    try:
        client = client_for(binding)
    except (PermissionDenied, ValidationError, ValueError, KeyError):
        # Construction and credential resolution do no network IO.
        raise DeliveryRejected('渠道发送配置不可用，消息尚未发出。') from None
    try:
        if payload.get('type') == 'template':
            from .channel_templates import check_before_send
            try:
                check_before_send(binding, payload, idempotency_key)
            except (ValidationError, PermissionDenied, ValueError, WhatsAppCloudError):
                raise DeliveryRejected('平台模板暂不能确认，消息尚未发出。') from None
        provider_key = idempotency_key
        if reference is not None:
            if binding.connection.provider == 'meta':
                payload['biz_opaque_callback_data'] = reference
            elif binding.connection.provider == 'ycloud':
                provider_key = reference
        return client.send_message(payload=payload, idempotency_key=provider_key)
    except WhatsAppCloudError as error:
        if error.ambiguous:
            raise
        raise DeliveryRejected('服务商未接受此消息。') from None


def drain_once(*, batch_size=25, workspace_id=None, stopped=None):
    """Bounded work; every attempt is claimed and rechecked by the domain core."""
    from django.db.models import Q
    from django.utils import timezone
    from siteos_conversations.delivery import deliver_one, reconcile_claim
    from siteos_conversations.models import DeliveryAttempt
    from .business_admission import MaintenanceUnavailable
    if type(batch_size) is not int or not 1 <= batch_size <= 100:
        raise ValueError('Invalid worker batch size')
    rows = DeliveryAttempt.objects.filter(message__conversation__account__inbox__site__enabled=True)
    if workspace_id is not None:
        rows = rows.filter(message__conversation__account__inbox__site_id=workspace_id)
    counts = {}
    expired = rows.filter(status='claimed').filter(
        Q(lease_expires_at__lte=timezone.now()) | Q(lease_expires_at__isnull=True))
    queued = rows.filter(status='queued', message__conversation__account__channel='whatsapp',
                         binding__connection__provider__in=('meta', 'ycloud'))
    for candidates, function in ((expired, reconcile_claim), (queued, deliver_one)):
        refs = list(candidates.order_by('id').values_list('id',
            'message__conversation__account__inbox__site_id')[:batch_size])
        for attempt_id, site_id in refs:
            if stopped is not None and stopped.is_set():
                return counts
            try:
                state = function(site_id, attempt_id, send) if function is deliver_one else function(site_id, attempt_id)
            except MaintenanceUnavailable:
                counts['maintenance'] = counts.get('maintenance', 0) + 1
                return counts
            counts[state] = counts.get(state, 0) + 1
    return counts
