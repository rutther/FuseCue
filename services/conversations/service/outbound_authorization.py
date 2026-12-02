"""Recheck the original person's current workspace and inbox rights before IO."""
from django.core.exceptions import PermissionDenied
from identity.access import context_for
from siteos_conversations import api


def authorize(message):
    if message.author_id is None:
        raise PermissionDenied('缺少发送人。')
    context = context_for(message.author, message.conversation.account.inbox.site_id)
    api._locked_thread(context, message.conversation_id, 'conversations.reply')
