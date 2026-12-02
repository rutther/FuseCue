"""Public stdlib-only installation control client, protocol 1.

Canonical source. The website's byte-identical generated copy ships with the
website; neither product imports the other's application or deployment engine.
"""
import json
import os
import socket
import struct
import re
import uuid

PROTOCOL_VERSION = 1
MAX_FRAME = 128 * 1024


def installation_origin(value,installation_id):
    """Optional initial-origin evidence, not live health or upgrade permission."""
    if value is None:return None
    try:
        if (not isinstance(value,dict) or set(value)!={'id','installation_id','epoch','status','head_fingerprint','error_code'}
                or not isinstance(installation_id,str) or str(uuid.UUID(installation_id))!=installation_id
                or value['installation_id']!=installation_id or not isinstance(value['id'],str)
                or str(uuid.UUID(value['id']))!=value['id'] or type(value['epoch']) is not int or value['epoch']<1
                or value['status'] not in ('running','verified','needs_review')):raise ValueError()
        if value['status']=='verified':
            if not isinstance(value['head_fingerprint'],str) or not re.fullmatch('[a-f0-9]{64}',value['head_fingerprint']) or value['error_code']!='':raise ValueError()
        elif value['head_fingerprint'] is not None or value['error_code']!=('origin_verification_required' if value['status']=='needs_review' else ''):raise ValueError()
    except (ValueError,TypeError,KeyError,AttributeError):
        raise ValueError('安装来源核验记录的范围或状态无效。') from None
    return dict(value)


def restore_reference(value):
    """Public source identity only; never an installed operation or permission."""
    if value is None:return None
    fields={'kind','installation_id','business_instance_id','source_deployment_id'}
    try:
        if (not isinstance(value,dict) or set(value)!=fields or value['kind']!='published_upgrade_backup_v1'
                or not isinstance(value['installation_id'],str)
                or str(uuid.UUID(value['installation_id']))!=value['installation_id']
                or any(not isinstance(value[key],str) or not re.fullmatch('[A-Za-z0-9._-]{1,100}',value[key])
                    for key in ('business_instance_id','source_deployment_id'))):raise ValueError()
    except (ValueError,TypeError,AttributeError):
        raise ValueError('还原来源引用无法核验，未将其作为已安装服务。') from None
    return dict(value)


class AgentUnavailable(ValueError):
    pass


class AgentRejected(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__('部署代理拒绝请求。' if code == 'invalid' else '安装操作冲突或记录不存在。')


def encode_frame(value):
    try:
        body = json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
        if len(body) > MAX_FRAME:
            raise ValueError()
        return len(body).to_bytes(4, 'big') + body
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise ValueError('部署代理消息无效或超出限额。') from None


def read_frame(stream):
    def pairs(rows):
        values = {}
        for key, value in rows:
            if key in values:
                raise ValueError()
            values[key] = value
        return values
    def finite(value):
        raise ValueError()
    try:
        prefix = stream.read(4)
        if len(prefix) != 4:
            raise ValueError()
        size = int.from_bytes(prefix, 'big')
        if not 1 <= size <= MAX_FRAME:
            raise ValueError()
        body = stream.read(size)
        if len(body) != size:
            raise ValueError()
        return json.loads(body, object_pairs_hook=pairs, parse_constant=finite)
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise AgentUnavailable('部署代理消息无效或不完整。') from None


class Client:
    def __init__(self, path, timeout=15, server_uid=0):
        path = os.fspath(path)
        if (not isinstance(path, str) or not path.startswith('/') or len(path) > 4096
                or '\x00' in path or type(server_uid) is not int or server_uid < 0
                or type(timeout) not in (int, float) or not 0 < timeout <= 60):
            raise ValueError('部署代理通信配置无效。')
        self.path, self.timeout, self.server_uid = path, timeout, server_uid

    def call(self, method, values):
        if not isinstance(method, str) or not 1 <= len(method) <= 40 or not isinstance(values, dict):
            raise ValueError('部署代理请求无效。')
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
                peer.settimeout(self.timeout)
                peer.connect(self.path)
                if (not hasattr(socket, 'SO_PEERCRED') or struct.unpack('3i', peer.getsockopt(
                        socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1] != self.server_uid):
                    raise AgentUnavailable('部署代理身份不匹配。')
                peer.sendall(encode_frame({'method': method, 'values': values}))
                with peer.makefile('rb') as stream:
                    response = read_frame(stream)
        except (OSError, AttributeError, struct.error):
            raise AgentUnavailable('部署代理不可达，请检查安装控制服务。') from None
        if not isinstance(response, dict) or type(response.get('ok')) is not bool:
            raise AgentUnavailable('部署代理响应无效。')
        if response['ok']:
            if 'value' not in response:
                raise AgentUnavailable('部署代理响应不完整。')
            return response['value']
        if response.get('error') in ('invalid', 'conflict'):
            raise AgentRejected(response['error'])
        raise AgentUnavailable('部署代理当前不能处理请求。')
