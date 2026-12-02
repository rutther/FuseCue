from django.core.exceptions import PermissionDenied, ValidationError
from django.http import FileResponse, Http404
from siteos_conversations import api
from siteos_conversations.models import Attachment
from siteos_whatsapp.types import WhatsAppCloudError
from . import media, channel_media


def attachment(request, *, context, attachment_id):
    threads = api.visible_conversations(context).filter(privacy_state='active')
    row = Attachment.objects.filter(pk=attachment_id, message__conversation__in=threads,
        retired_at__isnull=True).select_related('message').first()
    if row is None:
        raise Http404
    error = ''
    try:
        if request.method == 'POST' and row.status != 'ready':
            row = channel_media.fetch_attachment(context, row.pk)
        if row.status == 'ready':
            response = FileResponse(media.open_attachment(context, row.pk), as_attachment=True,
                filename=row.filename, content_type='application/octet-stream')
            response['Content-Security-Policy'] = "default-src 'none'; sandbox"
            response['X-Content-Type-Options'] = 'nosniff'
            return response
    except (media.MediaStorageError, WhatsAppCloudError, ValidationError, ValueError) as problem:
        error = problem.messages[0] if isinstance(problem, ValidationError) else str(problem)
    from .workspace import render_page
    response = render_page(request, context=context, route_name='inbox', title='会话附件',
        template='service/attachment.html', values={'attachment': row, 'error': error,
            'can_fetch': 'conversations.reply' in context.permissions}, styles=(), scripts=())
    response.status_code = 400 if error else 200
    return response
