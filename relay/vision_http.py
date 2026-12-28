"""HTTP for explicitly confirmed vision profiles. No fallback from HTTPS."""
import http.client
import ipaddress
import re
import socket
from urllib.parse import urlsplit

from . import endpoint


_LAN = tuple(map(ipaddress.ip_network, ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', 'fc00::/7')))


def _scope(ip):
    if ip.is_loopback:
        return 'loopback'
    if any(ip in block for block in _LAN):
        return 'lan'
    if endpoint.is_public_ip(str(ip)):
        return 'public'
    raise ValueError('视觉地址不可使用链路本地、组播或保留地址')


def _host_scope(host):
    if host == 'localhost':
        return 'loopback'
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # Reject alternate numeric representations, including integer and octal IPv4.
        if (re.fullmatch(r'(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*', host)
                or not all(endpoint._HOSTNAME_RE.fullmatch(part) for part in host.split('.'))):
            raise ValueError('视觉地址主机无效') from None
        if '.' not in host or host.endswith(endpoint._LOCAL_SUFFIXES):
            return 'lan'
        return 'public'
    if getattr(ip, 'ipv4_mapped', None) is not None:
        raise ValueError('请直接填写 IPv4 地址')
    return _scope(ip)


def validate(url):
    """Check the canonical URL without resolving names on save or refresh."""
    parts = urlsplit(url)
    if (parts.scheme != 'http' or not parts.hostname or parts.username is not None
            or parts.query or parts.fragment or not endpoint._PATH_RE.fullmatch(parts.path)):
        raise ValueError('视觉 HTTP 地址无效')
    return _host_scope(parts.hostname)


def _addresses(host, port, scope):
    if scope == 'public':
        return endpoint.resolve_public(host, port)
    infos = socket.getaddrinfo(host, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
    if not infos:
        raise ValueError('无法解析视觉服务地址')
    for family, kind, _, _, addr in infos:
        if (family not in (socket.AF_INET, socket.AF_INET6) or kind != socket.SOCK_STREAM
                or addr[1] != port or '%' in addr[0] or _scope(ipaddress.ip_address(addr[0])) != scope):
            raise ValueError('视觉服务地址与已确认的网络范围不匹配')
    return infos


class VisionHTTPConnection(http.client.HTTPConnection):
    """Preserve the selected Host header and connect only to checked addresses."""

    def __init__(self, url, timeout):
        scope = validate(url)
        parts = urlsplit(url)
        super().__init__(parts.hostname, parts.port or 80, timeout=timeout)
        self._targets = _addresses(self.host, self.port, scope)

    def connect(self):
        error = None
        for family, kind, proto, _, addr in self._targets:
            sock = socket.socket(family, kind, proto)
            try:
                sock.settimeout(self.timeout)
                sock.connect(addr)
            except OSError as exc:
                sock.close()
                error = exc
            else:
                self.sock = sock
                return
        raise error or OSError('无法连接视觉服务')
