"""Explicit versioned API allowlist; never a caller-supplied URL or SQL bridge."""
import json
import re
from urllib.parse import urlencode
from pluginhost.service_connections import flows
from pluginhost.service_connections.transport import ConnectionError


class RemoteError(ValueError):
    def __init__(self, message, *, status=503, uncertain=False):
        super().__init__(message)
        self.status, self.uncertain = status, uncertain


def integer(value, *, minimum=1):
    if type(value) is not int or not minimum <= value < 2**63:
        raise RemoteError('记录编号或版本无效。', status=400)
    return value


class ConversationClient:
    def __init__(self, context, connection_id):
        self.context = context
        self.connection, _ = flows.checked(context, connection_id)
        self.provider = flows.provider_for(self.connection)
        self.identity_checked = False

    def _token(self, scope):
        current, _ = flows.checked(self.context, self.connection.pk)
        if current.revision != self.connection.revision:
            raise RemoteError('连接配置已改变，请重新打开当前页面。', status=409)
        return flows.access_token(self.context, connection_id=self.connection.pk, scope=scope)

    def _identity(self, token):
        if self.identity_checked:
            return
        try:
            response = self.provider.transport.request('GET', '/api/v1/identity/',
                headers={'Authorization': 'Bearer ' + token})
            value = response.json()
            if (response.status != 200 or value.get('api_version') != '1'
                    or value.get('instance_key') != str(self.connection.remote_instance_key)):
                raise RemoteError('服务安装身份不匹配或尚未就绪，请到连接管理核对。')
        except ConnectionError:
            raise RemoteError('服务暂不可读取，未将异常显示为空会话。') from None
        self.identity_checked = True

    def _request(self, method, suffix, *, scope, payload=None, key=None, root=False):
        token = self._token(scope)
        self._identity(token)
        token = self._token(scope)
        if not root and (self.connection.remote_workspace_id is None or self.connection.remote_workspace_key is None):
            raise RemoteError('请先在连接管理中明确选择远程工作区。', status=409)
        base = '/api/v1/' if root else '/api/v1/workspaces/' + str(self.connection.remote_workspace_id) + '/'
        headers = {'Authorization': 'Bearer ' + token}
        body = b''
        if payload is not None:
            headers.update({'Content-Type': 'application/json', 'Idempotency-Key': key})
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
        try:
            response = self.provider.transport.request(method, base + suffix, body=body, headers=headers)
        except ConnectionError:
            raise RemoteError('服务未能确认操作结果。请保留原操作标识，核对记录后重试。' if method != 'GET'
                              else '服务暂不可读取，请稍后重试。', uncertain=method != 'GET') from None
        if response.status == 401:
            flows.disconnect_person(self.context, connection_id=self.connection.pk)
            raise flows.AuthorizationRequired('服务授权已失效，请重新授权。')
        asynchronous = response.status == 202
        if asynchronous and not (method == 'POST' and re.fullmatch(r'conversations/[1-9][0-9]*/send/', suffix)):
            raise RemoteError('服务返回未支持的异步结果，请核对原操作。', uncertain=method != 'GET')
        if response.status not in (200, 201, 202):
            messages = {400: '输入或分页已失效，请核对后重试。', 403: '当前人员或连接没有此范围的操作权限。',
                        404: '会话不存在或不在当前授权范围。', 409: '记录已被更新，请核对最新状态后再提交。'}
            raise RemoteError(messages.get(response.status, '服务未能确认操作结果。'),
                status=response.status if response.status in messages else 503,
                uncertain=method != 'GET' and response.status >= 500)
        try:
            value = response.json()
            if asynchronous:
                message = value.get('result_message') if isinstance(value, dict) else None
                if (not isinstance(message, dict) or type(message.get('id')) is not int or message['id'] <= 0
                        or message.get('direction') != 'outbound' or message.get('state') not in (
                            'queued', 'sending', 'sent', 'delivered', 'read', 'failed', 'unknown', 'cancelled')):
                    raise RemoteError('发送受理结果不完整，请核对原操作，不要重新创建发送。', uncertain=True)
            return value
        except ConnectionError:
            raise RemoteError('服务响应无法核对，请保留当前操作和输入。', uncertain=method != 'GET') from None

    def threads(self, *, query, scope, page):
        if not isinstance(query, str) or len(query) > 200 or scope not in ('open', 'closed', 'all'):
            raise RemoteError('筛选条件无效。', status=400)
        query = urlencode({'q': query, 'status': scope, 'page': integer(page), 'page_size': 25})
        return self._request('GET', 'conversations/?' + query, scope='conversations.read')

    def detail(self, conversation_id):
        return self._request('GET', f'conversations/{integer(conversation_id)}/', scope='conversations.read')

    def messages(self, conversation_id, *, page=1, cursor=None):
        if cursor is not None:
            if not isinstance(cursor, str) or not 1 <= len(cursor) <= 4096:
                raise RemoteError('消息历史位置无效，请重新读取最新消息。', status=400)
            query = {'cursor': cursor}
        else:
            query = {'page': integer(page), 'page_size': 50}
        return self._request('GET', f'conversations/{integer(conversation_id)}/messages/?' + urlencode(query),
                             scope='conversations.read')

    def workspaces(self):
        return self._request('GET', 'workspaces/', root=True, scope='workspaces.read')

    def panel(self):
        return self._request('GET', 'panel/', scope='panels.read')

    def command(self, conversation_id, *, action, revision, key, body=''):
        actions = {'note': ('notes', 'conversations.reply'), 'reply': ('send', 'conversations.reply'),
                   'claim': ('claim', 'conversations.assign'),
                   'read': ('read', 'conversations.reply'), 'open': ('status', 'conversations.reply'),
                   'closed': ('status', 'conversations.reply')}
        if (action not in actions or not isinstance(key, str) or not re.fullmatch('[A-Za-z0-9_.:-]{1,100}', key)
                or not isinstance(body, str) or len(body) > 20000 or (action == 'note' and not body.strip())):
            raise RemoteError('操作、输入或操作标识无效。', status=400)
        suffix, scope = actions[action]
        payload = {'expected_revision': integer(revision, minimum=0)}
        if action in ('note', 'reply'):
            payload['body'] = body
        elif action in ('open', 'closed'):
            payload['status'] = action
        return self._request('POST', f'conversations/{integer(conversation_id)}/{suffix}/',
                             scope=scope, payload=payload, key=key)
