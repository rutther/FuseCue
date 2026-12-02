"""Authenticated private media; never expose filesystem references or paths."""
from django.http import FileResponse
from django.urls import path
from . import media
from .http_api import endpoint, body, command_key, InvalidRequest


def upload_result(row):
    return {'upload_id': str(row.pk), 'attachment_id': row.attachment_id, 'state': row.state}


@endpoint('POST', scope='conversations.reply', created=True)
def reserve(request, *, context, message_id):
    values = body(request, ['filename', 'content_type', 'size_bytes', 'sha256'])
    return upload_result(media.reserve(context, message_id, key=command_key(request), **values))


@endpoint('PUT', scope='conversations.reply')
def upload(request, *, context, upload_id):
    if request.content_type != 'application/octet-stream':
        raise InvalidRequest
    row = media.upload(context, upload_id, request)
    return {'attachment_id': row.pk, 'status': row.status, 'size_bytes': row.size_bytes}


@endpoint('GET')
def download(request, *, context, attachment_id):
    attachment = media._readable(context, attachment_id)
    stream = media.open_attachment(context, attachment_id)
    try:
        response = FileResponse(stream, as_attachment=True, filename=attachment.filename,
                                content_type='application/octet-stream')
        response['Content-Security-Policy'] = "default-src 'none'; sandbox"
        response['X-Content-Type-Options'] = 'nosniff'
        return response
    except Exception:
        stream.close()
        raise


urlpatterns = [path('messages/<int:message_id>/attachments/', reserve),
    path('attachment-uploads/<uuid:upload_id>/', upload),
    path('attachments/<int:attachment_id>/content/', download)]
