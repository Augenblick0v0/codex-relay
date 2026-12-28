"""Full guest HTTP handler to a simulated pinned HTTPS connection, no network."""
import io
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from relay import endpoint, transport
from tests.test_core import Fixture


THREAD = '12345678-1234-7890-abcd-123456789012'
AGENT = 'codex_relay/0.180.0 (Debian 13.0.0; x86_64) dumb (codex_relay; 1.0)'
CLIENT = {'User-Agent': AGENT, 'Originator': 'codex_relay', 'Session-Id': THREAD,
          'Thread-Id': THREAD, 'X-Client-Request-Id': THREAD}


class RejectionTransport(Fixture):
    def setUp(self):
        super().setUp()
        self.submit()
        self.cfg['pin'] = {'codex_version': '0.180.0'}
        self.gate = transport.Gate(self.db, self.db.claim(), self.cfg, 'fixture')
        self.gate.thread_id = THREAD
        self.connection = MagicMock()
        self.response = self.connection.getresponse.return_value
        self.response.status = 403
        self.response.getheader.side_effect = lambda name, default=None: {
            'content-type': 'application/json', 'x-request-id': 'req-sample',
        }.get(name.lower(), default)
        self.response.read.return_value = (
            b'{"error":{"code":"unsupported_client","message":"PRIVATE_SENTINEL"}}')

    def post(self, extra=''):
        payload = json.dumps(dict(model=self.cfg['model'], instructions='Example', stream=True,
                           input=[dict(type='message', role='user', content='Test')])).encode()
        raw = ('POST /v1/responses HTTP/1.1\r\nContent-Type: application/json\r\n'
               'Content-Length: %s\r\nX-Arbitrary: PRIVATE_SENTINEL\r\n'
               'X-OpenAI-Internal-Codex-Responses-Lite: true\r\n' % len(payload))
        raw += ''.join('%s: %s\r\n' % item for item in CLIENT.items()) + extra + '\r\n'
        sock = MagicMock()
        sock.makefile.return_value = io.BytesIO(raw.encode() + payload)
        with patch.object(endpoint, 'resolve_public', return_value=[]), \
                patch.object(endpoint, 'PinnedHTTPSConnection', return_value=self.connection), \
                patch('relay.guard.policy', return_value={}), patch('relay.guard.budget'), \
                patch('relay.guard.live'):
            transport.Handler(sock, None, SimpleNamespace(gate=self.gate))
        return b''.join(c.args[0] for c in sock.sendall.call_args_list)

    def test_temporary_503_defers_only_this_task_and_honors_retry_after(self):
        from relay import recovery
        import time
        self.response.status = 503
        self.response.getheader.side_effect = lambda name, default=None: {
            'content-type': 'application/json', 'retry-after': '120',
        }.get(name.lower(), default)
        start = int(time.time())
        self.post()
        self.assertIsNone(self.db.meta('hold:' + self.gate.api_base_url))
        self.assertGreaterEqual(self.db.meta('retry_after:'+self.gate.sid), start+120)
        self.assertEqual(recovery.classify(self.db,self.gate.sid,self.gate.stop),'http_503')

    def test_real_origin_and_sanitized_rejection_survive_bridge(self):
        reply = self.post()
        sent = self.connection.request.call_args.args[3]
        self.assertEqual(sent, dict(CLIENT, **{'Accept': 'text/event-stream',
                        'Content-Type': 'application/json', 'Authorization': 'Bearer fixture'}))
        self.assertIn(b' 403 Forbidden', reply)
        self.assertIn(b'unsupported_client', reply)
        self.assertNotIn(b'PRIVATE_SENTINEL', reply)
        row = self.db.ledger.request(self.gate.attempt)
        self.assertEqual((row['upstream_status'], row['local_status'], row['sent'],
                          row['delivered'], row['upstream_request_id']), (403, 403, 1, 0, 'req-sample'))
        self.assertEqual(self.db.meta('hold:' + self.gate.api_base_url)['code'], 'unsupported_client')
        self.assertNotIn('PRIVATE_SENTINEL', str(self.db.ledger.errors()))
        self.assertIn(b' 403 Forbidden', self.post())
        self.connection.request.assert_called_once()
        self.assertEqual(len(self.db.ledger.requests()), 1)

    def test_unbound_or_duplicate_headers_are_not_forwarded(self):
        self.post('origiNator: PRIVATE_SENTINEL\r\n')
        sent = self.connection.request.call_args.args[3]
        self.assertFalse(set(sent).intersection(CLIENT))

    def test_unrelated_thread_ids_are_dropped(self):
        self.gate.thread_id = 'abcdefab-1234-7890-abcd-123456789012'
        self.post()
        sent = self.connection.request.call_args.args[3]
        self.assertEqual(set(sent).intersection(CLIENT), {'User-Agent', 'Originator'})

    def test_client_version_must_match_verified_release(self):
        self.gate.cfg['pin']['codex_version'] = '0.190.0'
        self.post()
        self.assertFalse(set(self.connection.request.call_args.args[3]).intersection(CLIENT))

    def test_received_status_survives_error_body_timeout(self):
        self.response.read.side_effect = TimeoutError('PRIVATE_SENTINEL')
        reply = self.post()
        self.assertIn(b' 403 Forbidden', reply)
        self.assertEqual(self.db.meta('hold:' + self.gate.api_base_url)['code'], 'http_403')
        self.assertEqual(self.db.ledger.errors()[0]['evidence'], 'body_read_failed')
        self.assertNotIn('PRIVATE_SENTINEL', str(self.db.ledger.errors()))

    def test_gateway_challenge_requires_explicit_signal(self):
        self.response.getheader.side_effect = lambda name, default=None: {
            'cf-mitigated': 'challenge', 'content-type': 'text/html',
        }.get(name.lower(), default)
        self.response.read.return_value = b'<html>PRIVATE_SENTINEL</html>'
        self.post()
        error = self.db.ledger.errors()[0]
        self.assertEqual((error['code'], error['confidence']), ('gateway_challenge', 'header'))
        self.assertNotIn('PRIVATE_SENTINEL', str(error))

    def test_slow_pinned_request_gets_only_local_processing_until_rejection(self):
        import time

        def delayed(*args):
            time.sleep(.09)
            return self.response.read.return_value

        self.response.read.side_effect = delayed
        with patch.object(transport, 'PROCESSING_INTERVAL', .01):
            wire = self.post()
        status = b'HTTP/1.1 102 Processing\r\n\r\n'
        prefix, final = wire.split(b'HTTP/1.0 403 Forbidden')
        self.assertGreaterEqual(prefix.count(status), 2)
        self.assertEqual(prefix.replace(status, b''), b'')
        self.assertNotIn(status, final)
        self.assertNotIn(b'PRIVATE_SENTINEL', wire)
        self.connection.request.assert_called_once()
        self.assertEqual(len(self.db.ledger.requests()), 1)
        self.assertEqual(self.db.ledger.request(self.gate.attempt)['delivered'], 0)

    def test_slow_verified_response_sent_once_after_interim_status(self):
        import time
        from tests.test_gateway import response_object, sse_bytes
        self.response.status = 200
        self.response.getheader.side_effect = lambda name, default=None: {
            'content-type': 'text/event-stream',
        }.get(name.lower(), default)
        body = sse_bytes([{'type': 'response.completed', 'response': response_object()}])

        def delayed(*args):
            time.sleep(.08)
            return body

        self.response.read.side_effect = delayed
        with patch.object(transport, 'PROCESSING_INTERVAL', .01):
            wire = self.post()
        interim, final = wire.split(b'HTTP/1.0 200 OK')
        self.assertGreaterEqual(interim.count(b'102 Processing'), 2)
        self.assertNotIn(b'102 Processing', final)
        self.assertNotIn(b'completed', interim)
        self.assertIn(b'response.completed', final)
        self.assertEqual(int(final.split(b'Content-Length: ')[1].split(b'\r\n')[0]),
                         len(final.split(b'\r\n\r\n', 1)[1]))
        self.connection.request.assert_called_once()
        request, = self.db.ledger.requests()
        self.assertEqual((request['delivered'], request['usage_verified'], request['sent']), (1, 1, 1))

    def test_keepalive_unused_for_http10_or_unpinned_clients(self):
        for version, cfg in [('HTTP/1.0', self.cfg), ('HTTP/1.1', {})]:
            handler = SimpleNamespace(request_version=version, wfile=io.BytesIO())
            with patch.object(transport.threading, 'Thread', side_effect=AssertionError):
                with transport._processing(handler, SimpleNamespace(cfg=cfg)):
                    self.assertEqual(handler.wfile.getvalue(), b'')
