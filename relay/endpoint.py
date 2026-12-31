"""Validation for the configured upstream endpoint.

``normalize_base_url`` is a purely local parser: it never resolves a name or
opens a socket.  DNS resolution happens only immediately before a request is
sent, where every answer must be a public address; the HTTPS connection is
then pinned to one of the validated addresses while TLS still verifies the
original host name (including SNI).
"""

from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import ssl
from urllib.parse import urlsplit

DEFAULT_BASE_URL = "https://api.pirten.com/v1"
LEGACY_BASE_URL = "https://free.pirten.com/v1"

_MAX_URL_LENGTH = 2048
_HOSTNAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_PATH_RE = re.compile(r"[A-Za-z0-9._~!$&'()*+,;=:@%/-]*\Z")
_BAD_PERCENT_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_LOCAL_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".lan",
    ".home.arpa",
    ".home",
    ".intranet",
    ".corp",
    ".localdomain",
)


def _public_ip(ip):
    """Return True only for a globally routable unicast address."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_global
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_unspecified
        and not getattr(ip, "is_site_local", False)
    )


def is_public_ip(value):
    """Whether *value* is a public unicast IP literal (no name resolution)."""
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    return _public_ip(ip)


def _normalize_host(host, bracketed):
    if bracketed:
        if "%" in host:
            raise ValueError("地址主机无效")
        try:
            ip = ipaddress.IPv6Address(host)
        except ValueError:
            raise ValueError("地址主机无效") from None
        if not _public_ip(ip):
            raise ValueError("地址不能指向本机或私网")
        return "[" + ip.compressed + "]"

    if ":" in host or not host:
        raise ValueError("地址主机无效")

    candidate = host.lower()
    if candidate.endswith("."):
        candidate = candidate[:-1]
    if not candidate or len(candidate) > 253 or "%" in candidate:
        raise ValueError("地址主机无效")

    try:
        candidate = candidate.encode("idna").decode("ascii").lower()
    except (UnicodeError, ValueError):
        raise ValueError("地址主机无效") from None

    try:
        ip = ipaddress.ip_address(candidate)
    except ValueError:
        ip = None
    if ip is not None:
        if not _public_ip(ip):
            raise ValueError("地址不能指向本机或私网")
        return str(ip)

    # Numeric-looking hosts such as 127.1 or 999.1.1.1 are invalid IPv4
    # spellings, never a public DNS name.
    if re.fullmatch(r"[0-9.]+", candidate):
        raise ValueError("地址主机无效")

    labels = candidate.split(".")
    if len(labels) < 2:
        raise ValueError("地址主机必须为公网域名")
    for label in labels:
        if not _HOSTNAME_RE.fullmatch(label):
            raise ValueError("地址主机无效")
    if any(candidate.endswith(suffix) for suffix in _LOCAL_SUFFIXES):
        raise ValueError("地址不能指向本机或私网")
    return candidate


def _split_netloc(netloc):
    """Return (host, port_text, bracketed) after rejecting credentials."""
    if "@" in netloc:
        raise ValueError("地址不能包含凭据")
    if netloc.startswith("["):
        end = netloc.find("]")
        if end == -1:
            raise ValueError("地址主机无效")
        host = netloc[1:end]
        rest = netloc[end + 1 :]
        if rest:
            if not rest.startswith(":") or not rest[1:]:
                raise ValueError("地址端口无效")
            port_text = rest[1:]
        else:
            port_text = ""
        return host, port_text, True

    if ":" in netloc:
        host, port_text = netloc.rsplit(":", 1)
        if ":" in host or not port_text or not host:
            raise ValueError("地址端口无效")
        return host, port_text, False
    return netloc, "", False


def normalize_base_url(value):
    """Validate and normalize an HTTPS public Base URL.

    The result has no query, fragment, credentials, trailing slash or trailing
    ``/responses``.  A missing/root path becomes ``/v1``; an explicit path is
    preserved apart from those trailing parts.  Errors are static Chinese
    ``ValueError`` messages and never echo the input.
    """
    if not isinstance(value, str):
        raise ValueError("地址必须为字符串")
    if not value or len(value) > _MAX_URL_LENGTH:
        raise ValueError("地址长度无效")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ValueError("地址不能包含空白或控制字符")
    if "\\" in value:
        raise ValueError("地址包含无效字符")
    if "?" in value:
        raise ValueError("地址不能包含查询参数")
    if "#" in value:
        raise ValueError("地址不能包含片段")

    try:
        parsed = urlsplit(value)
    except ValueError:
        raise ValueError("地址格式无效") from None

    if parsed.scheme.lower() != "https":
        raise ValueError("地址必须使用 HTTPS")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("地址不能包含凭据")
    if parsed.query or parsed.fragment:
        raise ValueError("地址不能包含查询参数")
    if not parsed.netloc:
        raise ValueError("地址主机无效")

    host_text, port_text, bracketed = _split_netloc(parsed.netloc)
    host = _normalize_host(host_text, bracketed)

    port = None
    if port_text:
        if not port_text.isascii() or not port_text.isdigit():
            raise ValueError("地址端口无效")
        port = int(port_text)
        if not 1 <= port <= 65535:
            raise ValueError("地址端口无效")

    path = parsed.path or ""
    if _BAD_PERCENT_RE.search(path) or not _PATH_RE.fullmatch(path):
        raise ValueError("地址路径无效")
    if any(part in (".", "..") for part in path.split("/")):
        raise ValueError("地址路径无效")

    path = path.rstrip("/")
    while path.endswith("/responses"):
        path = path[: -len("/responses")].rstrip("/")
    if not path:
        path = "/v1"

    authority = host
    if port is not None and port != 443:
        authority += ":" + str(port)
    return "https://" + authority + path


def request_url(value):
    """Return the normalized Responses endpoint for the configured Base URL."""
    return normalize_base_url(value) + "/responses"


def resolve_public(host, port=443):
    """Resolve *host* and return only getaddrinfo rows for public addresses.

    Every returned address must be public.  A mixed answer is refused rather
    than cherry-picked so a DNS reply cannot smuggle a loopback/private end
    point into the connection path.  Raising ValueError never includes host
    content in the message.
    """
    if not isinstance(host, str) or not host or any(
        ch.isspace() or ord(ch) < 0x20 for ch in host
    ):
        raise ValueError("地址主机无效")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("地址端口无效")

    try:
        infos = socket.getaddrinfo(host, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise ValueError("地址解析失败") from None
    if not infos:
        raise ValueError("地址解析失败")

    result = []
    seen = set()
    for info in infos:
        try:
            family, socktype, proto, canonname, sockaddr = info
        except (TypeError, ValueError):
            raise ValueError("地址解析结果不安全") from None
        if family not in (socket.AF_INET, socket.AF_INET6):
            raise ValueError("地址解析结果不安全")
        address = sockaddr[0] if sockaddr else ""
        if not isinstance(address, str) or "%" in address:
            raise ValueError("地址解析结果不安全")
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            raise ValueError("地址解析结果不安全") from None
        if not _public_ip(ip):
            raise ValueError("地址解析结果不是公网地址")
        key = (family, socktype, proto, sockaddr)
        if key not in seen:
            seen.add(key)
            result.append(info)
    return result


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection whose TCP target is a previously validated address.

    ``host`` is kept intact for certificate hostname checking and SNI.  The
    overridden ``connect`` never resolves the name again.

    Setting the optional ``proxy_address`` instance attribute to a
    ``(host, port)`` pair sends the TCP connection through an HTTP CONNECT
    tunnel.  Only validated public numeric IPv4 pinned addresses are accepted
    as tunnel targets; anything else fails instead of falling back to a
    direct connection.
    """

    def __init__(self, host, port, addresses, timeout, context=None):
        if context is None:
            context = ssl.create_default_context()
        super().__init__(host, port, timeout=timeout, context=context)
        self._pinned_addresses = tuple(addresses)
        if not self._pinned_addresses:
            raise ValueError("地址解析结果不安全")
        self.proxy_address = None

    def _proxy_targets(self):
        targets = []
        for info in self._pinned_addresses:
            try:
                family, socktype, proto, _canonname, sockaddr = info
            except (TypeError, ValueError):
                continue
            if family != socket.AF_INET:
                continue
            address = sockaddr[0] if sockaddr else ""
            if not isinstance(address, str) or "%" in address:
                continue
            try:
                ip = ipaddress.IPv4Address(address)
            except ValueError:
                continue
            if not _public_ip(ip):
                continue
            targets.append((family, socktype, proto, sockaddr))
        return targets

    def _open_proxy_tunnel(self, sock, sockaddr):
        port = sockaddr[1]
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("地址端口无效")
        authority = ("%s:%d" % (sockaddr[0], port)).encode("ascii")
        sock.sendall(b"CONNECT " + authority + b" HTTP/1.1\r\nHost: "
                     + authority + b"\r\n\r\n")
        response = bytearray()
        while not response.endswith(b"\r\n\r\n"):
            chunk = sock.recv(1)
            if not chunk:
                raise OSError("proxy closed")
            response.extend(chunk)
            if len(response) > 4096:
                raise OSError("proxy response too large")
        status = bytes(response).split(b"\r\n", 1)[0].split()
        if len(status) < 2 or not status[0].startswith(b"HTTP/") or status[1] != b"200":
            raise OSError("proxy tunnel rejected")

    def _connect_proxy(self):
        targets = self._proxy_targets()
        if not targets:
            raise ValueError("地址解析结果不安全")
        last = None
        for family, socktype, proto, sockaddr in targets:
            sock = socket.socket(family, socktype, proto)
            try:
                sock.settimeout(self.timeout)
                sock.connect(self.proxy_address)
                self._open_proxy_tunnel(sock, sockaddr)
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                return
            except OSError as exc:
                last = exc
                try:
                    sock.close()
                except OSError:
                    pass
                if isinstance(exc, ssl.SSLCertVerificationError):
                    raise
        if last is not None:
            raise last
        raise OSError("no pinned address")

    def connect(self):
        if self.proxy_address is not None:
            return self._connect_proxy()
        last = None
        for family, socktype, proto, _canonname, sockaddr in self._pinned_addresses:
            sock = socket.socket(family, socktype, proto)
            try:
                sock.settimeout(self.timeout)
                sock.connect(sockaddr)
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                return
            except OSError as exc:
                last = exc
                try:
                    sock.close()
                except OSError:
                    pass
                if isinstance(exc, ssl.SSLCertVerificationError):
                    raise
        if last is not None:
            raise last
        raise OSError("no pinned address")
