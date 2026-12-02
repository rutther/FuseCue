"""Administrator-approved network settings, never arbitrary browser commands."""
import ipaddress
import re
from urllib.parse import urlsplit


def validate_policy(value):
    if (not isinstance(value,dict) or set(value)!={'kind','port','public_url'}
            or value.get('kind')!='bridge-loopback' or type(value.get('port')) is not int
            or not 1024<=value['port']<=65535 or not isinstance(value.get('public_url'),str)):
        raise ValueError('独立业务网络策略无效。')
    return {'kind':'bridge-loopback','port':value['port'],'public_url':validate_origin(value['public_url'])}


def validate_origin(raw):
    if not isinstance(raw,str):
        raise ValueError('业务访问地址格式无效。')
    if len(raw)>1024 or any(c.isspace() or ord(c)<32 or ord(c)==127 for c in raw):
        raise ValueError('业务访问地址包含不支持的字符。')
    try:
        url=urlsplit(raw)
        host=url.hostname
        if (url.scheme not in ('https','http') or not host or url.username is not None or url.password is not None
                or url.path not in ('','/') or '?' in raw or '#' in raw
                or (url.port is not None and not 1<=url.port<=65535)):
            raise ValueError('Invalid origin')
        try:
            address=ipaddress.ip_address(host)
            host=address.compressed
        except ValueError:
            host=host.encode('idna').decode('ascii').lower()
            if len(host)>253 or any(not re.fullmatch('[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',part) for part in host.split('.')):
                raise ValueError('Invalid hostname')
        if url.scheme=='http' and host not in ('127.0.0.1','localhost','::1'):
            raise ValueError('HTTP is local only')
        authority=('['+host+']') if ':' in host else host
        if url.port is not None:authority+=':'+str(url.port)
        origin=url.scheme+'://'+authority+'/'
    except (ValueError,TypeError,UnicodeError):
        raise ValueError('业务访问地址要求明确HTTPS根地址；HTTP仅用于受控本机隧道。') from None
    return origin


def service_environment(policy):
    policy=validate_policy(policy)
    url=urlsplit(policy['public_url'])
    allowed_host=('['+url.hostname+']') if ':' in url.hostname else url.hostname
    return {'CONVERSATIONS_PUBLIC_URL':policy['public_url'],
            'CONVERSATIONS_ALLOWED_HOSTS':','.join(sorted({'127.0.0.1','localhost',allowed_host})),
            'CONVERSATIONS_LOCAL_HTTP':'1' if url.scheme=='http' else '0',
            'CONVERSATIONS_TRUST_PROXY':'1' if url.scheme=='https' else '0'}
