"""Bounded, pinned DNS transport. TLS still authenticates the original hostname."""
from dataclasses import dataclass
import http.client
import ipaddress
import json
import re
import socket
import ssl
from urllib.parse import unquote, urlsplit


class ConnectionError(ValueError):
    pass


def parse_json(body):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError()
            result[key] = value
        return result

    def nonfinite(value):
        raise ValueError()

    try:
        value = json.loads(body, object_pairs_hook=pairs, parse_constant=nonfinite)
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise ConnectionError('远程响应不是有效的有限 JSON 对象。') from None


class Endpoint:
    def __init__(self, origin, *, private_networks=(), allow_loopback_http=False):
        try:
            if (not isinstance(origin, str) or len(origin) > 1000
                    or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in origin)):
                raise ValueError()
            value = urlsplit(origin)
            host = value.hostname
            if (not host or value.username is not None or value.password is not None or '%' in host
                    or value.path not in ('', '/') or '?' in origin or '#' in origin
                    or value.scheme not in ('https', 'http')):
                raise ValueError()
            try:
                host = ipaddress.ip_address(host).compressed
            except ValueError:
                host = host.encode('idna').decode('ascii').lower()
                if len(host) > 253 or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
                                           for label in host.split('.')):
                    raise ValueError()
            self.scheme, self.host = value.scheme, host
            self.port = value.port or (443 if value.scheme == 'https' else 80)
            if not 1 <= self.port <= 65535:
                raise ValueError()
            if value.scheme == 'http' and (not allow_loopback_http or host not in ('127.0.0.1', '::1', 'localhost')):
                raise ValueError()
            self.private_networks = tuple(ipaddress.ip_network(network, strict=True) for network in private_networks)
            authority = '[' + host + ']' if ':' in host else host
            if value.port is not None and value.port != (443 if value.scheme == 'https' else 80):
                authority += ':' + str(value.port)
            self.origin = value.scheme + '://' + authority
        except (ValueError, TypeError, UnicodeError):
            raise ConnectionError('连接要求固定的 HTTPS 根地址；私网与本机演练由部署策略明确许可。') from None

    def addresses(self):
        try:
            rows = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
            values = []
            for row in rows:
                address = ipaddress.ip_address(row[4][0])
                if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
                    address = address.ipv4_mapped
                if (address.is_link_local or address.is_multicast or address.is_unspecified
                        or str(address) in ('100.100.100.200', 'fd00:ec2::254')):
                    raise ValueError()
                if not address.is_global and not any(address.version == network.version and address in network
                                                      for network in self.private_networks):
                    raise ValueError()
                if str(address) not in values:
                    values.append(str(address))
            if not 1 <= len(values) <= 32:
                raise ValueError()
            return values
        except (OSError, ValueError, TypeError, IndexError):
            raise ConnectionError('服务地址解析失败，或包含未经批准的网络目标。') from None


@dataclass(frozen=True)
class Response:
    status: int
    headers: dict
    body: bytes

    def json(self):
        return parse_json(self.body)


class Transport:
    def __init__(self, endpoint):
        self.endpoint = endpoint

    def connection(self):
        endpoint = self.endpoint
        address = endpoint.addresses()[0]
        if endpoint.scheme == 'https':
            value = http.client.HTTPSConnection(endpoint.host, endpoint.port, timeout=10,
                                                context=ssl.create_default_context())
        else:
            value = http.client.HTTPConnection(endpoint.host, endpoint.port, timeout=10)

        def pinned(target, timeout=10, source_address=None, **kwargs):
            if target != (endpoint.host, endpoint.port):
                raise ConnectionError('目标地址已改变。')
            # No second hostname resolution. HTTPSConnection wraps this socket
            # with endpoint.host as server_hostname and normal certificate checks.
            return socket.create_connection((address, endpoint.port), timeout, source_address, **kwargs)
        value._create_connection = pinned
        return value

    def request(self, method, path, *, body=b'', headers=None):
        try:
            parsed = urlsplit(path)
            if (method not in ('GET', 'POST', 'PUT', 'PATCH', 'DELETE') or not path.startswith('/')
                    or path.startswith('//') or parsed.scheme or parsed.netloc or parsed.fragment or '\\' in path
                    or any(ord(c) < 32 or ord(c) == 127 for c in path) or len(path) > 8192
                    or '..' in unquote(parsed.path).split('/')):
                raise ValueError()
            if not isinstance(body, bytes) or len(body) > 65536:
                raise ValueError()
            outgoing = {'Accept': 'application/json', **(headers or {}), 'Accept-Encoding': 'identity'}
            for key, value in outgoing.items():
                if (not isinstance(key, str) or not isinstance(value, str) or len(value) > 16384
                        or any(c in key + value for c in ('\r', '\n', '\x00'))
                        or key.lower() in ('host', 'cookie', 'proxy-authorization')):
                    raise ValueError()
        except (TypeError, ValueError, AttributeError):
            raise ConnectionError('请求路径、内容或请求头无效。') from None
        connection = None
        try:
            connection = self.connection()
            connection.request(method, path, body=body or None, headers=outgoing)
            response = connection.getresponse()
            raw_headers = response.getheaders()
            values = {key.lower(): value for key, value in raw_headers}
            if (300 <= response.status < 400 or values.get('content-encoding', 'identity') != 'identity'
                    or sum(key.lower() == 'content-length' for key, _ in raw_headers) > 1
                    or int(values.get('content-length', '0')) > 1024**2):
                raise ValueError()
            result = response.read(1024**2 + 1)
            if len(result) > 1024**2:
                raise ValueError()
            return Response(response.status, values, result)
        except (OSError, ValueError, http.client.HTTPException):
            raise ConnectionError('服务请求失败、被拒绝，或响应超出安全限制。') from None
        finally:
            if connection is not None:
                connection.close()
