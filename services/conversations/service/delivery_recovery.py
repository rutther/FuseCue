"""Evidence-based receipt reconciliation. No sender, credential mutation or retry."""
import hashlib,json,re,uuid
from cryptography.fernet import InvalidToken
from django.core.exceptions import PermissionDenied,ValidationError
from django.db import transaction
from identity.models import ChannelWebhookReceipt
from siteos_conversations import api,configuration
from siteos_conversations.models import ChannelAccount,Conversation,DeliveryAttempt,Message
from .channel_credentials import _cipher


def _event(row):
    try:
        from .channel_webhooks import _encoded
        envelope=json.loads(_cipher().decrypt(bytes(row.sealed)))
        event=envelope['event']
        if (row.kind!='status' or event['event_type']!='status' or envelope['key']!=str(row.key)
                or envelope['binding']!=row.binding_id or envelope['digest']!=row.digest
                or hashlib.sha256(_encoded(event)).hexdigest()!=row.digest):raise ValueError
        return event
    except (InvalidToken,ValueError,TypeError,KeyError):
        raise ValidationError('原验签收据的完整性未能核验，保留待处理。') from None


def _attempt(binding,event):
    external=event.get('message_id');api._text(external,255)
    if event.get('delivery_status') not in ('sent','delivered','read','failed'):
        raise ValidationError('平台状态尚不能用于投递核对。')
    status=event.get('status')
    if not isinstance(status,dict):raise ValidationError('缺少原平台状态证据。')
    exact=DeliveryAttempt.objects.filter(binding=binding,external_message_id=external).select_related('message__conversation').first()
    reference=status.get('biz_opaque_callback_data') if binding.connection.provider=='meta' else status.get('external_id')
    candidate=None
    if isinstance(reference,str) and reference.startswith('cv1:'):
        match=re.fullmatch(r'cv1:([a-f0-9-]{36}):([1-9][0-9]{0,18}):([a-f0-9]{32})',reference)
        if match:
            try:
                key=uuid.UUID(match[1]);nonce=uuid.UUID(hex=match[3]);epoch=int(match[2])
                if epoch>2**63-1:raise ValueError
            except (ValueError,TypeError):match=None
        if not match:raise ValidationError('原发送尝试的关联格式不匹配。')
        candidate=DeliveryAttempt.objects.filter(binding=binding,message__message_key=key,epoch=epoch,claim_token=nonce
                  ).select_related('message__conversation').first()
        if candidate is None:raise ValidationError('回执未能匹配原发送尝试。')
    elif exact is None and binding.connection.provider=='ycloud' and isinstance(reference,str):
        # Older YCloud sends already used this immutable message key as
        # externalId. Accept only one original epoch with a committed claim.
        try:key=uuid.UUID(reference)
        except ValueError:raise ValidationError('缺少可核验的原尝试关联。') from None
        rows=list(DeliveryAttempt.objects.filter(binding=binding,message__message_key=key)
                  .select_related('message__conversation')[:2])
        if len(rows)==1 and rows[0].epoch==1 and rows[0].claim_token is not None:candidate=rows[0]
    if candidate is not None and exact is not None and candidate.pk!=exact.pk:
        raise ValidationError('平台消息标识与原尝试关联冲突。')
    attempt=candidate or exact
    if attempt is None:raise ValidationError('没有足够证据关联原发送尝试；保留收据等待核对。')
    if (attempt.binding_id!=attempt.message.binding_id
            or attempt.message.conversation.account_id!=binding.account_id
            or attempt.message.direction!='outbound'
            or attempt.status not in ('claimed','unknown','accepted')
            or attempt.external_message_id not in ('',external)):
        raise ValidationError('原消息、尝试或绑定状态不符合核对条件。')
    recipient=status.get('recipient_id')
    if (not isinstance(recipient,str) or not recipient.strip()
            or recipient.lstrip('+')!=attempt.message.conversation.external_contact_id.lstrip('+')):
        raise ValidationError('状态回执的客户身份不符。')
    return attempt


def _authorized_row(context,actor,key):
    ref=ChannelWebhookReceipt.objects.select_related('binding__account__inbox','binding__connection').filter(
        pk=key,binding__account__inbox__site_id=context.site.pk).first()
    if ref is None:raise PermissionDenied('收据不在当前工作区。')
    account=ChannelAccount.objects.select_for_update().get(pk=ref.binding.account_id)
    configuration._inbox(context,actor,account.inbox_id)
    row=ChannelWebhookReceipt.objects.select_for_update().select_related('binding__account','binding__connection').get(pk=ref.pk)
    return row,account


@transaction.atomic
def review(context,receipt_key):
    actor=api._actor(context,'conversations.manage')
    row,account=_authorized_row(context,actor,receipt_key)
    result={'receipt_key':str(row.pk),'digest':row.digest,'state':row.state,'account_id':account.pk,
            'binding_id':row.binding_id,'can_reconcile':False,'reason':'收据已处理或不属于待核对状态。'}
    if row.state!='attention':return result
    try:
        event=_event(row);attempt=_attempt(row.binding,event);thread=attempt.message.conversation
        if not api.visible_conversations(context).filter(pk=thread.pk).exists() or thread.privacy_state!='active':
            raise PermissionDenied('会话受隐私或访问范围限制。')
        if account.active_binding_id!=row.binding_id or row.binding.retired_at is not None:
            raise ValidationError('原账号绑定已变化，保留原收据等待核对。')
        if attempt.message.state=='cancelled':raise ValidationError('原消息已取消，不能认定发送结果。')
        result.update(attempt_id=attempt.pk,message_id=attempt.message_id,conversation_id=thread.pk,
                      expected_revision=thread.revision,platform_message_id=event['message_id'],
                      platform_status=event['delivery_status'],attempt_status=attempt.status,
                      message_state=attempt.message.state,recipient=thread.external_contact_id,
                      can_reconcile=True,reason='验签收据已匹配原绑定、原尝试和客户。核对不会重新发送。')
    except ValidationError as error:result['reason']=error.messages[0]
    return result


def reconcile(context,*,receipt_key,digest,expected_revision,idempotency_key):
    if not isinstance(digest,str) or not re.fullmatch('[a-f0-9]{64}',digest):
        raise ValidationError('缺少原收据摘要。')
    if type(expected_revision) is not int or expected_revision<0:raise ValidationError('缺少原会话版本。')
    def authorize(actor):
        subject=_authorized_row(context,actor,receipt_key)
        from siteos_conversations.models import ConfigurationReceipt
        previous=ConfigurationReceipt.objects.filter(site=context.site,actor=actor,key=idempotency_key,
            command='message.delivery_reconciled').first()
        if previous is not None:
            result=Message.objects.filter(pk=previous.result.get('id'),binding_id=subject[0].binding_id,
                conversation__in=api.visible_conversations(context),conversation__privacy_state='active').first()
            if result is None:raise PermissionDenied('原消息的当前访问或隐私权限已变化。')
        return subject
    def change(actor,subject):
        row,account=subject
        if row.state!='attention' or row.digest!=digest:
            raise api.CommandConflict('收据已经变化或处理，请刷新核对。')
        if account.active_binding_id!=row.binding_id or row.binding.retired_at is not None:
            raise ValidationError('原账号绑定已变化，不能将原收据用于新绑定。')
        event=_event(row);attempt=_attempt(row.binding,event)
        thread=Conversation.objects.select_for_update().get(pk=attempt.message.conversation_id)
        if not api.visible_conversations(context).filter(pk=thread.pk).exists() or thread.privacy_state!='active':
            raise PermissionDenied('无法在当前范围核对此会话。')
        if thread.revision!=expected_revision:raise api.CommandConflict('会话已更新，请刷新证据后重试。')
        if attempt.message.state=='cancelled':raise ValidationError('原消息已取消，保留原收据。')
        from .channel_webhooks import _status,_time
        _time(event['status'].get('timestamp'))
        _status(row.binding,event,allow_unknown=True)
        row.state='processed';row.error_code='';row.sealed=b''
        row.save(update_fields=['state','error_code','sealed','updated_at'])
        return Message.objects.get(pk=attempt.message_id),{
            'inbox_id':account.inbox_id,'account_id':account.pk,'conversation_id':thread.pk,
            'receipt_id':str(row.pk),'receipt_digest':row.digest,'attempt_id':attempt.pk,
            'binding_id':row.binding_id,'platform_message_id':event['message_id'],
            'platform_status':event['delivery_status'],'evidence':'authenticated_provider_receipt'}
    return configuration._execute(context,'message.delivery_reconciled',idempotency_key,
        {'receipt_key':str(receipt_key),'digest':digest,'revision':expected_revision},Message,authorize,change)
