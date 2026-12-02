"""Executable contract for local sessions and configured standard OAuth APIs."""
from .http_api import endpoint
from django.conf import settings
from serviceauth.config import resource_uri, SCOPES, MACHINE_SCOPES


def ref(name):
    return {'$ref': '#/components/schemas/' + name}


def obj(properties, required=None):
    return {'type': 'object', 'properties': properties, 'required': list(properties) if required is None else required,
            'additionalProperties': False}


def response(schema):
    return {'description': '已读取或持久化的真实结果', 'content': {'application/json': {'schema': schema}}}


@endpoint('GET', workspace=False, allow_machine=True)
def document(request):
    integer = {'type': 'integer', 'minimum': 0}
    text = {'type': 'string'}
    boolean = {'type': 'boolean'}
    moment = {'type': ['string', 'null'], 'format': 'date-time'}
    person = {'anyOf': [obj({'id': integer, 'name': text}), {'type': 'null'}]}
    schemas = {
        'Account': obj({'id': integer, 'key': {'type': 'string', 'format': 'uuid'}, 'name': text, 'channel': text,
            'display_identity': text, 'inbox_id': integer, 'inbox_name': text, 'state': {'enum': ['draft', 'ready', 'paused']},
            'receive_enabled': boolean, 'send_enabled': boolean, 'revision': integer}),
        'Conversation': obj({'id': integer, 'display_name': text, 'external_contact_id': text,
            'status': {'enum': ['open', 'closed']}, 'privacy_state': {'enum': ['active', 'restricted', 'erased']},
            'revision': integer, 'owner': person, 'unread_count': integer, 'reply_due': boolean,
            'last_message_at': moment, 'last_message_preview': text, 'account': ref('Account')}),
        'Message': obj({'id': integer, 'key': {'type': 'string', 'format': 'uuid'},
            'direction': {'enum': ['inbound', 'outbound', 'internal']}, 'kind': text, 'body': text,
            'state': {'enum': ['received', 'queued', 'sending', 'sent', 'delivered', 'read', 'failed', 'unknown', 'note', 'cancelled']},
            'occurred_at': moment, 'author': person}),
        'Inbox': obj({'id': integer, 'name': text, 'enabled': boolean, 'revision': integer}),
        'Pagination': obj({'page': integer, 'page_size': integer, 'pages': integer, 'total': integer,
            'start': integer, 'end': integer, 'next': {'type': ['integer', 'null']}, 'previous': {'type': ['integer', 'null']}}),
        'Error': obj({'error': obj({'code': text, 'detail': text, 'current_revision': {'type': ['integer', 'null']}}, ['code', 'detail'])})}
    paths = {}
    try:
        origin = resource_uri().removesuffix('/api/v1/')
    except ValueError:
        origin = None
    base = '/api/v1/workspaces/{workspace_id}/'
    workspace = {'name': 'workspace_id', 'in': 'path', 'required': True, 'schema': {'type': 'integer', 'minimum': 1}}
    conversation = {'name': 'conversation_id', 'in': 'path', 'required': True, 'schema': {'type': 'integer', 'minimum': 1}}
    pagination = [{'name': name, 'in': 'query', 'schema': {'type': 'integer', 'minimum': 1, 'maximum': maximum}}
                  for name, maximum in [('page', 1000000), ('page_size', 100)]]
    def operation(url, method, summary, schema, *, parameters=(), payload=None, status='200', scopes=None, machine=False):
        common = ([workspace] if '{workspace_id}' in url else []) + ([conversation] if '{conversation_id}' in url else [])
        value = {'summary': summary, 'operationId': method + '_' + url.replace('/api/v1/', '').replace('/', '_').replace('{', '').replace('}', ''),
                 'parameters': common + list(parameters), 'responses': {status: response(schema),
                    **{code: {'description': label, 'content': {'application/json': {'schema': ref('Error')}}}
                       for code, label in [('400', '输入无效'), ('401', '未登录'), ('403', '授权或CSRF校验失败'),
                                           ('404', '不在可见范围'), ('409', '版本或幂等内容冲突')]}}}
        if payload is not None:
            value['parameters'].extend([
                {'name': 'Idempotency-Key', 'in': 'header', 'required': True,
                 'schema': {'type': 'string', 'pattern': '^[A-Za-z0-9_.:-]{1,100}$'}},
                {'name': 'X-CSRFToken', 'in': 'header', 'required': False, 'schema': text,
                 'description': 'Cookie人员会话写入时必需；已验证的OAuth Bearer请求不用Cookie授权。'}])
            value['requestBody'] = {'required': True, 'content': {'application/json': {'schema': payload}}}
        value['security'] = [{'sessionAuth': []}]
        if origin:
            required = scopes or ['conversations.read']
            value['security'].append({'personOAuth': required})
            if machine:
                value['security'].append({'machineOAuth': required})
        paths.setdefault(url, {})[method] = value
    def page(name):
        return obj({'results': {'type': 'array', 'items': ref(name)}, 'pagination': ref('Pagination')})
    operation('/api/v1/identity/', 'get', '当前独立服务的安装身份',
        obj({'instance_key': {'type': 'string', 'format': 'uuid'}, 'instance_id': text,
             'api_version': {'const': '1'}, 'release_digest': text}), scopes=['workspaces.read'], machine=True)
    paths['/api/v1/identity/']['get']['responses']['503'] = response(ref('Error'))
    operation('/api/v1/workspaces/', 'get', '当前登录人员获准访问的工作区', obj({'results': {'type': 'array',
        'items': obj({'id': integer, 'key': {'type': 'string', 'format': 'uuid'}, 'name': text, 'role': text})}}),
        scopes=['workspaces.read'], machine=True)
    filters = pagination + [{'name': name, 'in': 'query', 'schema': schema} for name, schema in (
        ('q', {'type': 'string', 'maxLength': 200}), ('status', {'enum': ['open', 'closed', 'all']}),
        ('owner', {'enum': ['all', 'mine', 'unassigned']}), ('inbox', {'type': 'integer', 'minimum': 1}))]
    operation(base + 'conversations/', 'get', '按授权范围查询会话，默认进行中', page('Conversation'), parameters=filters)
    schemas['ConversationDetail'] = obj({**schemas['Conversation']['properties'],
        'actions': {'type': 'array', 'items': {'enum': ['note', 'claim', 'read', 'open', 'closed']}}})
    operation(base + 'conversations/{conversation_id}/', 'get', '读取会话详情、当前版本和实时操作权限', ref('ConversationDetail'))
    operation(base + 'conversations/{conversation_id}/messages/', 'get', '按时间倒序读取消息，下一页为更早记录',
              page('Message'), parameters=pagination)
    for action, summary, extra in [('notes', '保存内部备注，不向渠道外发', {'body': {'type': 'string', 'minLength': 1, 'maxLength': 20000}}),
            ('claim', '将会话分配给当前人员', {}), ('read', '标记已读', {}),
            ('status', '关闭或重新打开会话', {'status': {'enum': ['open', 'closed']}})]:
        output = ref('Conversation')
        if action == 'notes':
            output = {'allOf': [ref('Conversation')], 'description': '响应另含result_message，表示真实内部备注记录。'}
            # Command results explicitly allow the additional message field.
            output = {**schemas['Conversation'], 'properties': {**schemas['Conversation']['properties'], 'result_message': ref('Message')}}
        operation(base + 'conversations/{conversation_id}/' + action + '/', 'post', summary, output,
                  payload=obj({'expected_revision': integer, **extra}), scopes=['conversations.read'] +
                  ([] if action == 'read' else ['conversations.assign' if action == 'claim' else 'conversations.reply']))
    operation(base + 'inboxes/', 'get', '列出有权查看的收件范围', obj({'results': {'type': 'array', 'items': ref('Inbox')}}))
    operation(base + 'conversations/{conversation_id}/send/', 'post',
        '持久受理对外文本回复；202不代表平台送达',
        {**schemas['Conversation'], 'properties': {**schemas['Conversation']['properties'],
            'result_message': ref('Message')}, 'required': [*schemas['Conversation']['required'], 'result_message']},
        payload=obj({'expected_revision': integer, 'body': {'type': 'string', 'minLength': 1, 'maxLength': 4096}}),
        status='202', scopes=['conversations.reply'])
    operation(base + 'inboxes/', 'post', '管理员创建收件范围（幂等）', ref('Inbox'),
              payload=obj({'name': {'type': 'string', 'minLength': 1, 'maxLength': 120}}), status='201',
              scopes=['conversations.read', 'conversations.admin'])
    operation(base + 'accounts/', 'get', '管理范围内的渠道账号，不返回密钥引用', page('Account'), parameters=pagination,
              scopes=['conversations.read', 'conversations.manage'])
    operation(base + 'events/', 'get', '按游标读取获准查看的事件摘要，不返回原始载荷',
        obj({'results': {'type': 'array', 'items': obj({'id': integer, 'type': text, 'conversation_id': {'type': ['integer', 'null']},
            'occurred_at': moment, 'data': {'type': 'object', 'additionalProperties': {'type': ['integer', 'string', 'boolean', 'null']}}})},
            'next_cursor': {'type': 'string', 'pattern': '^p1:[0-9]+$'}, 'has_more': boolean}), parameters=[
                {'name': 'cursor', 'in': 'query', 'description': '使用next_cursor；旧版非零after必须重新从起点同步并按事件id去重。',
                 'schema': {'type': 'string', 'pattern': '^p1:[0-9]+$'}},
                {'name': 'limit', 'in': 'query', 'schema': {'type': 'integer', 'minimum': 1, 'maximum': 100}}],
              scopes=['events.read'], machine=True)
    operation(base + 'panel/', 'get', '当前授权范围的会话计数，带实际采样时间', obj({
        'workspace_id': integer, 'sampled_at': moment,
        'conversations': obj({'total': integer, 'open': integer, 'closed': integer}), 'definition': text}),
        scopes=['panels.read'], machine=True)
    upload_result = obj({'upload_id': {'type': 'string', 'format': 'uuid'}, 'attachment_id': integer,
                         'state': {'enum': ['reserved', 'writing', 'ready', 'failed']}})
    message_id = {'name': 'message_id', 'in': 'path', 'required': True,
                  'schema': {'type': 'integer', 'minimum': 1}}
    reserve_url = base + 'messages/{message_id}/attachments/'
    operation(reserve_url, 'post', '为自己的内部备注预留私有附件容量，不外发', upload_result,
        parameters=[message_id], status='201', scopes=['conversations.read', 'conversations.reply'],
        payload=obj({'filename': {'type': 'string', 'minLength': 1, 'maxLength': 255},
            'content_type': {'type': 'string', 'maxLength': 120}, 'size_bytes': {'type': 'integer', 'minimum': 1},
            'sha256': {'type': 'string', 'pattern': '^[a-f0-9]{64}$'}}))
    paths[reserve_url]['post']['responses'].update({code: response(ref('Error')) for code in ('503', '507')})
    upload_url = base + 'attachment-uploads/{upload_id}/'
    operation(upload_url, 'put', '上传有界字节流；只由原人员执行原预留任务',
        obj({'attachment_id': integer, 'status': {'const': 'ready'}, 'size_bytes': integer}),
        parameters=[{'name': 'upload_id', 'in': 'path', 'required': True, 'schema': {'type': 'string', 'format': 'uuid'}},
                    {'name': 'X-CSRFToken', 'in': 'header', 'required': False, 'schema': text,
                     'description': 'Cookie人员会话必需；OAuth Bearer保留原人员与工作区范围。'}],
        scopes=['conversations.read', 'conversations.reply'])
    binary = {'type': 'string', 'format': 'binary'}
    paths[upload_url]['put']['requestBody'] = {'required': True,
        'content': {'application/octet-stream': {'schema': binary}}}
    paths[upload_url]['put']['responses']['503'] = response(ref('Error'))
    download_url = base + 'attachments/{attachment_id}/content/'
    operation(download_url, 'get', '下载当前授权内的私有附件，强制下载且不缓存', {},
        parameters=[{'name': 'attachment_id', 'in': 'path', 'required': True,
                     'schema': {'type': 'integer', 'minimum': 1}}])
    paths[download_url]['get']['responses']['200'] = {'description': '已核对的私有字节流',
        'content': {'application/octet-stream': {'schema': binary}}}
    paths[download_url]['get']['responses']['503'] = response(ref('Error'))
    security = {'sessionAuth': {'type': 'apiKey', 'in': 'cookie', 'name': settings.SESSION_COOKIE_NAME}}
    if origin:
        scopes = {name: label for name, label in SCOPES.items()
                  if name != 'openid' or settings.OAUTH2_PROVIDER['OIDC_ENABLED']}
        security['personOAuth'] = {'type': 'oauth2', 'flows': {'authorizationCode': {
            'authorizationUrl': origin + '/oauth/authorize/', 'tokenUrl': origin + '/oauth/token/',
            'scopes': scopes}}, 'description': '人员授权码+S256 PKCE；按实时成员及连接范围取交集。'}
        security['machineOAuth'] = {'type': 'oauth2', 'flows': {'clientCredentials': {
            'tokenUrl': origin + '/oauth/token/', 'scopes': {name: SCOPES[name] for name in sorted(MACHINE_SCOPES)}}},
            'description': '无人员身份；只允许明确开放的工作区、事件摘要和面板接口。'}
    return {'openapi': '3.1.0', 'info': {'title': '独立会话服务 · REST API', 'version': '1.0.0',
        'description': 'Cookie人员会话保留CSRF；OAuth使用固定服务受众。机器不能执行人员操作；异步渠道发送尚未在此合同开放。'},
        'servers': [{'url': '/'}], 'security': [{'sessionAuth': []}], 'paths': paths,
        'components': {'schemas': schemas, 'securitySchemes': security}}
