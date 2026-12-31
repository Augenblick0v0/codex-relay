"""Offline tests for the fixed loopback CONNECT route to api.pirten.com.

Nothing here resolves, connects, or contacts a real network destination:
sockets, TLS contexts and the pinned connection factory are all replaced by
in-memory doubles.
"""

import socket
import ssl
import unittest
from unittest.mock import MagicMock, patch

from relay import endpoint, transport


ADDRESSES = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 443))]
IPV6_ROW = (socket.AF_INET6, socket.SOCK_STREAM, 6, '',
            ('2606:4700:4700::1111', 443, 0, 0))
PROXY = ('127.0.0.1', 18080)
CONNECT_OK = b'HTTP/1.1 200 Connection Established\r\n\r\n'


class FakeSocket:
    """A scripted TCP socket: it records the CONNECT payload, no network."""

    def __init__(self, response=CONNECT_OK, connect_error=None):
        self.response = bytearray(response)
        self.connect_error = connect_error
        self.connect_calls = []
        self.sent = []
        self.timeouts = []
        self.closed = 0

    def settimeout(self, timeout):
        self.timeouts.append(timeout)

    def connect(self, address):
        self.connect_calls.append(address)
        if self.connect_error is not None:
            raise self.connect_error

    def sendall(self, data):
        self.sent.append(data)

    def recv(self, size):
        chunk = bytes(self.response[:size])
        del self.response[:size]
        return chunk

    def close(self):
        self.closed += 1


class ProxyConnectionTests(unittest.TestCase):
    def connection(self, addresses=None, context=None):
        return endpoint.PinnedHTTPSConnection(
            'api.pirten.com', 443, ADDRESSES if addresses is None else addresses,
            17, context=context or MagicMock())

    def test_connect_uses_validated_ipv4_target_and_keeps_sni(self):
        context = MagicMock()
        tls = object()
        context.wrap_socket.return_value = tls
        raw = FakeSocket()
        with patch('relay.endpoint.socket.socket', return_value=raw) as factory:
            conn = self.connection(context=context)
            conn.proxy_address = PROXY
            conn.connect()
        self.assertIs(conn.sock, tls)
        factory.assert_called_once_with(socket.AF_INET, socket.SOCK_STREAM, 6)
        self.assertEqual(raw.connect_calls, [PROXY])
        self.assertEqual(b''.join(raw.sent),
                         b'CONNECT 93.184.216.34:443 HTTP/1.1\r\n'
                         b'Host: 93.184.216.34:443\r\n\r\n')
        self.assertNotIn(b'api.pirten.com', b''.join(raw.sent))
        context.wrap_socket.assert_called_once_with(raw, server_hostname='api.pirten.com')

    def test_connect_has_no_credentials_or_body_before_tls(self):
        context = MagicMock()
        raw = FakeSocket()
        with patch('relay.endpoint.socket.socket', return_value=raw):
            conn = self.connection(context=context)
            conn.proxy_address = PROXY
            conn.connect()
        wire = b''.join(raw.sent)
        self.assertEqual(wire.count(b'CONNECT '), 1)
        for secret in (b'Authorization', b'Bearer', b'secret', b'payload'):
            self.assertNotIn(secret, wire)

    def test_ipv6_addresses_are_filtered_and_ipv4_is_tunnelled(self):
        context = MagicMock()
        raw = FakeSocket()
        with patch('relay.endpoint.socket.socket', return_value=raw) as factory:
            conn = self.connection(addresses=[IPV6_ROW] + ADDRESSES, context=context)
            conn.proxy_address = PROXY
            conn.connect()
        factory.assert_called_once_with(socket.AF_INET, socket.SOCK_STREAM, 6)
        self.assertEqual(raw.connect_calls, [PROXY])
        self.assertIn(b'CONNECT 93.184.216.34:443 ', b''.join(raw.sent))

    def test_non_ipv4_only_fails_safely_without_any_socket(self):
        cases = [
            [IPV6_ROW],
            [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 443))],
            [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('10.0.0.1', 443))],
            [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('not-an-ip', 443))],
        ]
        for addresses in cases:
            with self.subTest(addresses=addresses):
                context = MagicMock()
                conn = self.connection(addresses=addresses, context=context)
                conn.proxy_address = PROXY
                with patch('relay.endpoint.socket.socket') as factory:
                    with self.assertRaises(ValueError):
                        conn.connect()
                factory.assert_not_called()
                context.wrap_socket.assert_not_called()
                self.assertIsNone(conn.sock)

    def test_proxy_rejection_is_failure_without_tls(self):
        context = MagicMock()
        raw = FakeSocket(b'HTTP/1.1 407 Proxy Authentication Required\r\n\r\n')
        with patch('relay.endpoint.socket.socket', return_value=raw):
            conn = self.connection(context=context)
            conn.proxy_address = PROXY
            with self.assertRaises(OSError):
                conn.connect()
        context.wrap_socket.assert_not_called()
        self.assertIsNone(conn.sock)
        self.assertEqual(raw.closed, 1)

    def test_proxy_connection_failure_never_falls_back_to_target(self):
        context = MagicMock()
        raw = FakeSocket(connect_error=ConnectionResetError('unreachable'))
        with patch('relay.endpoint.socket.socket', return_value=raw) as factory:
            conn = self.connection(context=context)
            conn.proxy_address = PROXY
            with self.assertRaises(OSError):
                conn.connect()
        factory.assert_called_once_with(socket.AF_INET, socket.SOCK_STREAM, 6)
        self.assertEqual(raw.connect_calls, [PROXY])
        self.assertNotIn(('93.184.216.34', 443), raw.connect_calls)
        context.wrap_socket.assert_not_called()
        self.assertEqual(raw.closed, 1)

    def test_certificate_failure_is_not_retried_on_another_address(self):
        context = MagicMock()
        context.wrap_socket.side_effect = ssl.SSLCertVerificationError('untrusted')
        raw = FakeSocket()
        second = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.35', 443))]
        with patch('relay.endpoint.socket.socket', return_value=raw) as factory:
            conn = self.connection(addresses=ADDRESSES + second, context=context)
            conn.proxy_address = PROXY
            with self.assertRaises(ssl.SSLCertVerificationError):
                conn.connect()
        factory.assert_called_once_with(socket.AF_INET, socket.SOCK_STREAM, 6)
        context.wrap_socket.assert_called_once_with(raw, server_hostname='api.pirten.com')

    def test_falls_back_to_next_ipv4_target_within_one_connect(self):
        context = MagicMock()
        first = FakeSocket(b'HTTP/1.1 403 Forbidden\r\n\r\n')
        second = FakeSocket()
        second_address = (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.35', 443))
        with patch('relay.endpoint.socket.socket', side_effect=[first, second]):
            conn = self.connection(addresses=ADDRESSES + [second_address], context=context)
            conn.proxy_address = PROXY
            conn.connect()
        self.assertEqual(first.connect_calls, [PROXY])
        self.assertEqual(second.connect_calls, [PROXY])
        self.assertIn(b'CONNECT 93.184.216.35:443 ', b''.join(second.sent))
        context.wrap_socket.assert_called_once_with(second, server_hostname='api.pirten.com')

    def test_default_connection_remains_direct(self):
        context = MagicMock()
        raw = FakeSocket()
        context.wrap_socket.return_value = object()
        conn = self.connection(context=context)
        self.assertIsNone(conn.proxy_address)
        with patch('relay.endpoint.socket.socket', return_value=raw):
            conn.connect()
        self.assertEqual(raw.connect_calls, [('93.184.216.34', 443)])
        context.wrap_socket.assert_called_once_with(raw, server_hostname='api.pirten.com')


class DummyConnection:
    """Stand-in for PinnedHTTPSConnection used to observe transport._connect."""

    def __init__(self, host, port, addresses, timeout):
        self.host = host
        self.port = port
        self.addresses = addresses
        self.timeout = timeout
        self.proxy_address = None
        self.auto_open = True
        self.connect_calls = 0
        self.closed = 0

    def connect(self):
        self.connect_calls += 1

    def close(self):
        self.closed += 1


class TransportRouteTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict('os.environ', {'CODEX_RELAY_PROXY_PORT':'18080'})
        env.start()
        self.addCleanup(env.stop)

    def test_optional_route_defaults_and_invalid_ports(self):
        with patch.dict('os.environ', clear=True):
            self.assertIsNone(transport.proxy_address())
        with patch.dict('os.environ', {'CODEX_RELAY_PROXY_PORT':'99999'}):
            with self.assertRaises(ValueError):
                transport.proxy_address()

    def test_pirten_host_uses_proxy_route_and_sets_optional_attribute(self):
        made = []

        def factory(*args, **kwargs):
            conn = DummyConnection(*args, **kwargs)
            made.append(conn)
            return conn

        meta = {}
        with patch.object(endpoint, 'PinnedHTTPSConnection', factory):
            conn = transport._connect('api.pirten.com', 443, ADDRESSES, 17, meta)
        self.assertEqual(meta['route'], 'proxy')
        self.assertEqual(meta['connect_attempts'], 1)
        self.assertEqual(conn.proxy_address, PROXY)
        self.assertEqual(len(made), 1)

    def test_other_model_hosts_are_not_routed_through_proxy(self):
        for host in ('api.example.com', 'free.pirten.com', 'api.pirten.com.example.com',
                     'evilapi.pirten.com', 'api.pirten.com.'):
            with self.subTest(host=host):
                made = []

                def factory(*args, **kwargs):
                    conn = DummyConnection(*args, **kwargs)
                    made.append(conn)
                    return conn

                meta = {}
                with patch.object(endpoint, 'PinnedHTTPSConnection', factory):
                    conn = transport._connect(host, 443, ADDRESSES, 17, meta)
                self.assertEqual(meta['route'], 'direct')
                self.assertIsNone(conn.proxy_address)
                self.assertEqual(len(made), 1)

    def test_transient_proxy_connect_error_retries_once_through_proxy(self):
        created = []

        class Flaky(DummyConnection):
            def connect(self):
                self.connect_calls += 1
                if len(created) == 1:
                    raise ConnectionResetError('reset')

        def factory(*args, **kwargs):
            conn = Flaky(*args, **kwargs)
            created.append(conn)
            return conn

        meta = {}
        with patch.object(endpoint, 'PinnedHTTPSConnection', factory):
            conn = transport._connect('api.pirten.com', 443, ADDRESSES, 17, meta)
        self.assertEqual(len(created), 2)
        self.assertEqual(meta['connect_attempts'], 2)
        self.assertEqual(meta['first_connect_error'], 'reset')
        self.assertEqual(meta['route'], 'proxy')
        for item in created:
            self.assertEqual(item.proxy_address, PROXY)
        self.assertEqual(conn, created[-1])

    def test_certificate_error_on_proxy_route_is_not_retried(self):
        created = []

        class CertFail(DummyConnection):
            def connect(self):
                self.connect_calls += 1
                raise ssl.SSLCertVerificationError('untrusted')

        def factory(*args, **kwargs):
            conn = CertFail(*args, **kwargs)
            created.append(conn)
            return conn

        meta = {}
        with patch.object(endpoint, 'PinnedHTTPSConnection', factory):
            with self.assertRaises(ssl.SSLCertVerificationError):
                transport._connect('api.pirten.com', 443, ADDRESSES, 17, meta)
        self.assertEqual(len(created), 1)
        self.assertEqual(meta['route'], 'proxy')

    def test_proxy_exhaustion_has_no_direct_route(self):
        created = []

        class AlwaysReset(DummyConnection):
            def connect(self):
                self.connect_calls += 1
                raise ConnectionResetError('reset')

        def factory(*args, **kwargs):
            conn = AlwaysReset(*args, **kwargs)
            created.append(conn)
            return conn

        meta = {}
        with patch.object(endpoint, 'PinnedHTTPSConnection', factory):
            with self.assertRaises(OSError):
                transport._connect('api.pirten.com', 443, ADDRESSES, 17, meta)
        self.assertEqual(len(created), 2)
        self.assertEqual([item.proxy_address for item in created], [PROXY, PROXY])
        self.assertEqual(meta['route'], 'proxy')

    def test_upstream_default_base_url_marks_proxy_on_connection(self):
        response = MagicMock()
        response.status = 200
        response.getheader.side_effect = lambda name, default=None: {
            'Content-Encoding': 'identity', 'Content-Type': 'application/json',
        }.get(name, default)
        response.read.return_value = b'{}'
        connection = MagicMock()
        connection.getresponse.return_value = response
        with patch.object(endpoint, 'resolve_public', return_value=ADDRESSES), \
                patch.object(endpoint, 'PinnedHTTPSConnection', return_value=connection):
            code, typ, data = transport.upstream(b'payload', 'secret')
        self.assertEqual((code, typ, data), (200, 'application/json', b'{}'))
        self.assertEqual(connection.proxy_address, PROXY)
        connection.request.assert_called_once()


if __name__ == '__main__':
    unittest.main()
