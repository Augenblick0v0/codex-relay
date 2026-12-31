"""Offline tests for endpoint validation, pinned TLS and Gate config limits.

No test opens a socket or contacts an upstream: DNS, sockets and TLS wrapping
are either replaced with in-memory doubles or the connection object is mocked.
"""

from unittest.mock import MagicMock, patch
import json
import socket
import unittest

from relay import endpoint, transport


class NormalizeTests(unittest.TestCase):
    def test_valid_urls(self):
        cases = {
            'https://api.example.com': 'https://api.example.com/v1',
            'https://api.example.com/': 'https://api.example.com/v1',
            'https://api.example.com/v1': 'https://api.example.com/v1',
            'https://api.example.com/v1/': 'https://api.example.com/v1',
            'https://api.example.com/v1/responses': 'https://api.example.com/v1',
            'https://api.example.com/v1/responses/': 'https://api.example.com/v1',
            'https://api.example.com/custom/path/': 'https://api.example.com/custom/path',
            'https://api.example.com/custom/path/responses/': 'https://api.example.com/custom/path',
            'HTTPS://API.Example.COM:8443/Proxy/V1/': 'https://api.example.com:8443/Proxy/V1',
            'https://api.example.com:443/v1': 'https://api.example.com/v1',
            'https://8.8.8.8/v1': 'https://8.8.8.8/v1',
            'https://[2606:4700:4700::1111]/v1/': 'https://[2606:4700:4700::1111]/v1',
            'https://api.example.com./v1': 'https://api.example.com/v1',
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(endpoint.normalize_base_url(value), expected)

    def test_invalid_urls_are_static_value_errors(self):
        values = [
            None, 1, b'https://api.example.com', '', '   ',
            'api.example.com', 'http://api.example.com', 'ftp://api.example.com',
            'https://user:pass@api.example.com', 'https://user@api.example.com',
            'https://api.example.com/v1?x=1', 'https://api.example.com/v1?',
            'https://api.example.com/v1#frag', 'https://api.example.com/v1#',
            'https://localhost/v1', 'https://localhost:8443/v1',
            'https://api.localhost/v1', 'https://api.local/v1',
            'https://127.0.0.1/v1', 'https://10.0.0.1/v1',
            'https://172.16.0.1/v1', 'https://192.168.1.1/v1',
            'https://169.254.169.254/v1', 'https://0.0.0.0/v1',
            'https://100.64.0.1/v1', 'https://198.18.0.1/v1',
            'https://[::1]/v1', 'https://[fe80::1]/v1',
            'https://api.example.com:0/v1', 'https://api.example.com:65536/v1',
            'https://api.example.com:abc/v1', 'https://api.example.com:/v1',
            'https://', 'https:///v1', 'https://bad..example.com/v1',
            'https://-bad.example.com/v1', 'https://bad-.example.com/v1',
            'https://bad_host.example.com/v1', 'https://api.example.com/v1/../x',
            'https://api.example.com/v1/%zz', 'https://api.example.com\\@evil.com/v1',
            'https://api.example.com/v1\n',
        ]
        for value in values:
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as caught:
                    endpoint.normalize_base_url(value)
                message = str(caught.exception)
                self.assertTrue(message)
                self.assertTrue(any(ord(ch) > 127 for ch in message))
                if isinstance(value, str) and len(value) > 4:
                    self.assertNotIn(value, message)

    def test_request_url_appends_once(self):
        self.assertEqual(endpoint.request_url('https://api.example.com'), 'https://api.example.com/v1/responses')
        self.assertEqual(endpoint.request_url('https://api.example.com/v1/'), 'https://api.example.com/v1/responses')

    def test_public_ip(self):
        self.assertTrue(endpoint.is_public_ip('8.8.8.8'))
        self.assertTrue(endpoint.is_public_ip('2606:4700:4700::1111'))
        for value in ('127.0.0.1', '10.1.2.3', '172.16.0.1', '192.168.1.1',
                      '169.254.1.1', '100.64.1.1', '198.18.1.1', '::1', 'fe80::1',
                      '224.0.0.1', '0.0.0.0', '::ffff:127.0.0.1', 'not-an-ip'):
            with self.subTest(value=value):
                self.assertFalse(endpoint.is_public_ip(value))


class ResolveTests(unittest.TestCase):
    def infos(self, *addresses):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (address, 443)) for address in addresses]

    def test_public_only(self):
        rows = self.infos('93.184.216.34')
        with patch('relay.endpoint.socket.getaddrinfo', return_value=rows) as lookup:
            self.assertEqual(endpoint.resolve_public('api.example.com'), rows)
        lookup.assert_called_once_with('api.example.com', 443, socket.AF_UNSPEC, socket.SOCK_STREAM)

    def test_mixed_or_private_answer_rejected(self):
        for rows in (self.infos('93.184.216.34', '10.0.0.5'), self.infos('127.0.0.1'), []):
            with self.subTest(rows=rows):
                with patch('relay.endpoint.socket.getaddrinfo', return_value=rows):
                    with self.assertRaises(ValueError):
                        endpoint.resolve_public('api.example.com')

    def test_resolution_error(self):
        with patch('relay.endpoint.socket.getaddrinfo', side_effect=socket.gaierror('no dns')):
            with self.assertRaises(ValueError):
                endpoint.resolve_public('api.example.com')


class PinnedConnectionTests(unittest.TestCase):
    def setUp(self):
        self.addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 443))]

    def test_connects_to_pinned_address_and_keeps_sni(self):
        context = MagicMock()
        tls = object()
        context.wrap_socket.return_value = tls
        raw = MagicMock()
        with patch('relay.endpoint.socket.socket', return_value=raw) as socket_factory, \
                patch('relay.endpoint.socket.getaddrinfo', side_effect=AssertionError('must not resolve again')):
            conn = endpoint.PinnedHTTPSConnection('api.example.com', 443, self.addresses, 17, context=context)
            conn.connect()
        socket_factory.assert_called_once_with(socket.AF_INET, socket.SOCK_STREAM, 6)
        raw.settimeout.assert_called_once_with(17)
        raw.connect.assert_called_once_with(('93.184.216.34', 443))
        context.wrap_socket.assert_called_once_with(raw, server_hostname='api.example.com')
        self.assertIs(conn.sock, tls)

    def test_default_context_is_verifying(self):
        context = MagicMock()
        raw = MagicMock()
        with patch('relay.endpoint.ssl.create_default_context', return_value=context) as make_context, \
                patch('relay.endpoint.socket.socket', return_value=raw):
            conn = endpoint.PinnedHTTPSConnection('api.example.com', 443, self.addresses, 17)
            conn.connect()
        make_context.assert_called_once_with()
        self.assertIs(conn._context, context)
        context.wrap_socket.assert_called_once_with(raw, server_hostname='api.example.com')

    def test_certificate_failure_does_not_try_another_address(self):
        import ssl
        context = MagicMock()
        context.wrap_socket.side_effect = ssl.SSLCertVerificationError('untrusted')
        raw = MagicMock()
        addresses = self.addresses + [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.35', 443))]
        with patch('relay.endpoint.socket.socket', return_value=raw) as sockets:
            conn = endpoint.PinnedHTTPSConnection('api.example.com', 443, addresses, 17, context=context)
            with self.assertRaises(ssl.SSLCertVerificationError):
                conn.connect()
        self.assertEqual(sockets.call_count,1)
        raw.close.assert_called_once_with()

    def test_falls_back_to_next_pinned_address(self):
        context = MagicMock()
        context.wrap_socket.return_value = object()
        first, second = MagicMock(), MagicMock()
        first.connect.side_effect = OSError('unreachable')
        addresses = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.35', 443)),
        ]
        with patch('relay.endpoint.socket.socket', side_effect=[first, second]):
            conn = endpoint.PinnedHTTPSConnection('api.example.com', 443, addresses, 17, context=context)
            conn.connect()
        first.connect.assert_called_once_with(('93.184.216.34', 443))
        first.close.assert_called_once_with()
        second.connect.assert_called_once_with(('93.184.216.35', 443))


class UpstreamTests(unittest.TestCase):
    def response(self, status=200, body=b'{}'):
        r = MagicMock()
        r.status = status
        r.getheader.side_effect = lambda name, default=None: {
            'Content-Encoding': 'identity', 'Content-Type': 'application/json; charset=utf-8',
        }.get(name, default)
        r.read.return_value = body
        return r

    def test_uses_normalized_url_and_pinned_connection(self):
        response = self.response()
        connection = MagicMock()
        connection.getresponse.return_value = response
        addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 443))]
        with patch.object(endpoint, 'resolve_public', return_value=addresses) as resolve, \
                patch.object(endpoint, 'PinnedHTTPSConnection', return_value=connection) as connect:
            code, typ, data = transport.upstream(
                b'payload', 'secret', base_url='https://api.example.com/custom/', timeout=33)
        self.assertEqual((code, typ, data), (200, 'application/json', b'{}'))
        resolve.assert_called_once_with('api.example.com', 443)
        connect.assert_called_once_with('api.example.com', 443, addresses, 33)
        connection.request.assert_called_once_with(
            'POST', '/custom/responses', b'payload',
            {'Content-Type': 'application/json', 'Accept': 'text/event-stream',
             'Authorization': 'Bearer secret'})
        connection.close.assert_called_once_with()

    def test_non_200_is_returned_without_redirect_follow_up(self):
        response = self.response(status=302, body=b'')
        connection = MagicMock()
        connection.getresponse.return_value = response
        addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 443))]
        with patch.object(endpoint, 'resolve_public', return_value=addresses), \
                patch.object(endpoint, 'PinnedHTTPSConnection', return_value=connection):
            result = transport.upstream(b'p', 's', base_url='https://api.example.com')
        self.assertEqual(result, (302, '', b''))
        connection.request.assert_called_once()
        connection.close.assert_called_once_with()


class FakeStore:
    def __init__(self):
        self.reserved = 0
        self.changed = []

    def get(self, key):
        return {'session': 1,'calls':self.reserved}

    def reserve(self, key, session, stop_at):
        self.reserved += 1
        return self.reserved

    def change(self, key, states, tokens=None):
        self.changed.append(tokens)
        return True


class GateConfigTests(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.cfg = {'model': 'm', 'stop_tokens': 100000, 'warn_tokens': 90000,
                    'handoff_at': 50, 'stop_at': 60}
        self.usage = {'input_tokens': 10, 'total_tokens': 12}

    def gate(self, send, **extra):
        cfg = dict(self.cfg)
        cfg.update(extra)
        return transport.Gate(self.store, 'k', cfg, 'synthetic', send)

    def call(self, gate, body):
        data = json.dumps(dict(body, instructions='fixture', stream=True,
                               input=[dict(type='message', role='user', content='example')])).encode()
        with patch.object(transport.gateway, 'finish', return_value=self.usage):
            return gate.request(data)

    def test_invalid_new_config_fields(self):
        for extra in ({'api_timeout': 9}, {'api_timeout': 601}, {'api_timeout': True},
                      {'max_output_tokens': -1}, {'max_output_tokens': 128001},
                      {'max_output_tokens': '10'}, {'reasoning_effort': 'turbo'},
                      {'api_base_url': 'http://api.example.com'}):
            with self.subTest(extra=extra):
                with self.assertRaises(ValueError):
                    self.gate(lambda *_: None, **extra)

    def test_defaults_are_backwards_compatible(self):
        gate = self.gate(lambda *_: None)
        self.assertEqual(gate.api_timeout, 180)
        self.assertEqual(gate.max_output_tokens, 0)
        self.assertEqual(gate.reasoning_effort, 'auto')
        self.assertEqual(gate.api_base_url, endpoint.DEFAULT_BASE_URL)

    def test_max_output_tokens_takes_the_smaller_value(self):
        for given, expected in ((None, 1000), (500, 500), (5000, 1000)):
            with self.subTest(given=given):
                captured = []
                gate = self.gate(lambda p, s: (captured.append(p) or (200, 'application/json', b'{}')),
                                 max_output_tokens=1000)
                body = {'model': 'm'}
                if given is not None:
                    body['max_output_tokens'] = given
                with patch.object(transport.gateway, 'finish', return_value=self.usage):
                    self.assertEqual(self.call(gate, body)[0], 200)
                self.assertEqual(json.loads(captured[0])['max_output_tokens'], expected)

    def test_zero_budget_does_not_override(self):
        captured = []
        gate = self.gate(lambda p, s: (captured.append(p) or (200, 'application/json', b'{}')),
                         max_output_tokens=0)
        self.call(gate, {'model': 'm', 'max_output_tokens': 321})
        self.assertEqual(json.loads(captured[0])['max_output_tokens'], 321)

    def test_reasoning_effort_override_and_auto(self):
        captured = []
        gate = self.gate(lambda p, s: (captured.append(p) or (200, 'application/json', b'{}')),
                         reasoning_effort='high')
        self.call(gate, {'model': 'm', 'reasoning': {'summary': 'auto'}})
        self.assertEqual(json.loads(captured[0])['reasoning'], {'summary': 'auto', 'effort': 'high'})

        captured.clear()
        gate = self.gate(lambda p, s: (captured.append(p) or (200, 'application/json', b'{}')))
        self.call(gate, {'model': 'm', 'reasoning': {'effort': 'low'}})
        self.assertEqual(json.loads(captured[0])['reasoning'], {'effort': 'low'})

    def test_default_sender_gets_cfg_base_and_timeout(self):
        called = {}
        def fake_upstream(payload, secret, **kwargs):
            called.update(payload=payload, secret=secret, **kwargs)
            return 200, 'application/json', b'{}'
        gate = self.gate(None, api_timeout=45,
                         api_base_url='https://api.example.com/proxy/responses/')
        with patch.object(transport, 'upstream', side_effect=fake_upstream) as send:
            status = self.call(gate, {'model': 'm'})[0]
        self.assertEqual(status, 200)
        send.assert_called_once()
        self.assertEqual(called['secret'], 'synthetic')
        self.assertEqual(called['base_url'], 'https://api.example.com/proxy')
        self.assertEqual(called['timeout'], 45)

    def test_injected_send_keeps_two_argument_contract(self):
        seen = []
        def send(payload, secret):
            seen.append((payload, secret))
            return 200, 'application/json', b'{}'
        gate = self.gate(send)
        self.assertEqual(self.call(gate, {'model': 'm'})[0], 200)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][1], 'synthetic')

    def test_injected_send_receives_both_applied_limits(self):
        seen = []
        gate = self.gate(lambda p, s: (seen.append(p) or (200, 'application/json', b'{}')),
                         max_output_tokens=700, reasoning_effort='low')
        self.call(gate, {'model': 'm'})
        sent = json.loads(seen[0])
        self.assertEqual(sent['max_output_tokens'], 700)
        self.assertEqual(sent['reasoning'], {'effort': 'low'})


if __name__ == '__main__':
    unittest.main()
