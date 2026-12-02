"""Small PC review entry over existing receipt and configuration transactions."""
import uuid
from django import forms
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.shortcuts import redirect
from django.urls import reverse
from identity.models import ChannelWebhookReceipt
from siteos_conversations import api,views
from siteos_conversations.models import DeliveryAttempt
from . import delivery_recovery


class ReconcileForm(forms.Form):
    digest=forms.RegexField('[a-f0-9]{64}',widget=forms.HiddenInput)
    expected_revision=forms.IntegerField(min_value=0,widget=forms.HiddenInput)
    idempotency_key=forms.CharField(max_length=100,widget=forms.HiddenInput)
    confirmed=forms.BooleanField(label='已核对原消息、账号与平台证据；本操作不会重新发送')


def recovery(request,*,context,receipt_key=None):
    api._actor(context,'conversations.manage')
    inboxes=views._managed_inboxes(context)
    rows=ChannelWebhookReceipt.objects.filter(binding__account__inbox__in=inboxes,
        state='attention',kind='status').select_related('binding__account').order_by('created_at','key')
    page=Paginator(rows,25).get_page(request.GET.get('page'))
    for row in page.object_list:
        row.review_url=reverse('conversations:delivery_recovery_detail',kwargs={'site_id':context.site.pk,'receipt_key':row.pk})
    evidence=delivery_recovery.review(context,receipt_key) if receipt_key else None
    error='';status=200;form=None
    if evidence and evidence['can_reconcile']:
        form=ReconcileForm(request.POST if request.method=='POST' else None,initial={
            'digest':evidence['digest'],'expected_revision':evidence['expected_revision'],'idempotency_key':uuid.uuid4().hex})
    if request.method=='POST':
        # Validate replay against the original supplied key even if this
        # browser lost the successful response and the receipt is processed.
        submitted=ReconcileForm(request.POST)
        form=submitted
        if receipt_key is None or not submitted.is_valid():
            error='请核对当前证据并确认操作。';status=400
        else:
            try:
                data=submitted.cleaned_data
                delivery_recovery.reconcile(context,receipt_key=receipt_key,digest=data['digest'],
                    expected_revision=data['expected_revision'],idempotency_key=data['idempotency_key'])
                return redirect(reverse('conversations:delivery_recovery_detail',kwargs={'site_id':context.site.pk,'receipt_key':receipt_key}))
            except api.CommandConflict as failure:error=str(failure);status=409
            except ValidationError as failure:error=failure.messages[0];status=400
        # Refresh evidence after a conflict, retaining the submitted form.
        evidence=delivery_recovery.review(context,receipt_key) if receipt_key else None
    unknown=DeliveryAttempt.objects.filter(status='unknown',message__conversation__in=api.visible_conversations(context),
        message__conversation__privacy_state='active').select_related('message__conversation__account').order_by('id')
    from .workspace import render_page
    response=render_page(request,context=context,route_name='runtime',title='投递核对',
        template='service/delivery_recovery.html',styles=(),scripts=(),values={
            'receipts':page,'evidence':evidence,'form':form,'error':error,'unknown_count':unknown.count(),
            'unknown_attempts':list(unknown[:25]),'back_url':reverse('conversations:runtime',kwargs={'site_id':context.site.pk})})
    response.status_code=status
    return response
