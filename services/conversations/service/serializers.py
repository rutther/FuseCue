"""Deliberate response allowlists; never serialize raw model dictionaries."""


def account(value):
    return {'id': value.pk, 'key': str(value.account_key), 'name': value.name, 'channel': value.channel,
            'display_identity': value.display_identity, 'inbox_id': value.inbox_id, 'inbox_name': value.inbox.name,
            'state': value.state, 'receive_enabled': value.receive_enabled, 'send_enabled': value.send_enabled,
            'revision': value.revision}


def conversation(value):
    return {'id': value.pk, 'display_name': value.display_name, 'external_contact_id': value.external_contact_id,
            'status': value.status, 'privacy_state': value.privacy_state, 'revision': value.revision,
            'owner': {'id': value.owner_id, 'name': value.owner.get_username()} if value.owner_id else None,
            'unread_count': value.unread_count, 'reply_due': value.reply_due,
            'last_message_at': value.last_message_at, 'last_message_preview': value.last_message_preview,
            'account': account(value.account)}


def message(value):
    return {'id': value.pk, 'key': str(value.message_key), 'direction': value.direction, 'kind': value.kind,
            'body': value.body, 'state': value.state, 'occurred_at': value.occurred_at,
            'author': {'id': value.author_id, 'name': value.author.get_username()} if value.author_id else None}


def inbox(value):
    return {'id': value.pk, 'name': value.name, 'enabled': value.enabled, 'revision': value.revision}
