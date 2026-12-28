"""Account sync HTTP API: authentication, origin checks, validation and broker handoff."""
import http.client
import json
import sys
import threading
import types
import unittest
from http.server import HTTPServer
from unittest.mock import patch

from relay import web


STATE = {
    'source': 'browser', 'auto_minutes': 0, 'version': 0, 'state': 'idle',
    'error_code': '', 'last_attempt': None, 'retry_at': None, 'next_at': None,
    'fresh': False, 'last_success': None,
}
INTERVALS = (0, 1, 5, 15, 30, 60)


class FakeAccountSync:
    def __init__(self):
        self.calls = []
        self.result = None
        self.error = None

    def handle(self, root, action, payload):
        self.calls.append((root, action, payload))
        if self.error is not None:
            raise self.error
        return self.result


class AccountApiTests(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(('127.0.0.1', 0), web.Console)
        self.server.host = '127.0.0.1:' + str(self.server.server_port)
        self.server.auth = web.Auth(b'local fixture')
        self.thread = threading.Thread(target=self.server.serve_forever, args=(.02,), daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.cookie = ''
        self.origin = 'https://' + self.server.host
        self.fake = FakeAccountSync()
        self.fake.result = json.loads(json.dumps(STATE))
        module = types.ModuleType('relay.account_sync')
        module.handle = self.fake.handle
        patcher = patch.dict(sys.modules, {'relay.account_sync': module})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.broker_calls = []

        def broker(message):
            self.broker_calls.append(message)
            try:
                return web.operation(message)
            except ValueError as exc:
                text = str(exc)
                if not text or len(text) >= 180 or not any('\u4e00' <= ch <= '\u9fff' for ch in text):
                    text = '参数错误，请检查配置。'
                return {'error': text}

        patcher = patch.object(web, 'request_broker', side_effect=broker)
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, path, data=None, origin=None, headers=None, raw=None, method=None):
        client = http.client.HTTPConnection(self.server.host, timeout=3)
        h = {'X-Relay-UI': '1', 'Content-Type': 'application/json',
             'Origin': origin or self.origin, 'Cookie': self.cookie}
        if headers:
            h.update(headers)
        for key in [key for key, value in h.items() if value is None]:
            del h[key]
        if raw is not None:
            body = raw
        elif data is not None:
            body = json.dumps(data)
        else:
            body = None
        if method is None:
            method = 'GET' if data is None and raw is None else 'POST'
        client.request(method, path, body, h)
        response = client.getresponse()
        content = response.read()
        client.close()
        return response.status, response.headers, content

    def login(self):
        status, headers, _ = self.call('/api/login', {'password': 'local fixture'})
        self.assertEqual(status, 200)
        self.cookie = headers['Set-Cookie'].split(';')[0]

    def test_requires_login(self):
        cases = [('/api/account-sync', None),
                 ('/api/account-sync/refresh', {}),
                 ('/api/account-sync/settings', {'auto_minutes': 0, 'version': 0})]
        for path, data in cases:
            with self.subTest(path=path):
                status, _, _ = self.call(path, data)
                self.assertEqual(status, 401)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.broker_calls, [])

    def test_post_requires_origin_and_ui_headers(self):
        self.login()
        self.assertEqual(self.call('/api/account-sync/refresh', {},
                                   origin='https://other.invalid')[0], 403)
        self.assertEqual(self.call('/api/account-sync/settings',
                                   {'auto_minutes': 0, 'version': 0},
                                   headers={'X-Relay-UI': None})[0], 403)
        self.assertEqual(self.call('/api/account-sync/settings',
                                   {'auto_minutes': 0, 'version': 0},
                                   headers={'Origin': None})[0], 403)
        self.assertEqual(self.call('/api/account-sync/refresh', {},
                                   headers={'Content-Type': 'text/plain'})[0], 403)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.broker_calls, [])

    def test_get_reads_state_without_refresh(self):
        self.login()
        for _ in range(2):
            status, headers, body = self.call('/api/account-sync')
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), self.fake.result)
            self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertEqual(self.fake.calls,
                         [(web.ROOT, 'read', {}), (web.ROOT, 'read', {})])
        self.assertEqual(self.broker_calls[0],
                         {'op': 'account_sync', 'action': 'read', 'payload': {}})
        self.assertEqual([call[1] for call in self.fake.calls], ['read', 'read'])

    def test_refresh_accepts_only_empty_object(self):
        self.login()
        status, _, body = self.call('/api/account-sync/refresh', {})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), self.fake.result)
        self.assertEqual(self.fake.calls, [(web.ROOT, 'refresh', {})])
        self.assertEqual(self.broker_calls,
                         [{'op': 'account_sync', 'action': 'refresh', 'payload': {}}])

    def test_settings_accepts_every_interval(self):
        self.login()
        expected = []
        for version, minutes in enumerate(INTERVALS):
            data = {'auto_minutes': minutes, 'version': version}
            status, _, body = self.call('/api/account-sync/settings', data)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), self.fake.result)
            expected.append((web.ROOT, 'settings', dict(data)))
        self.assertEqual(self.fake.calls, expected)
        self.assertEqual([message['payload'] for message in self.broker_calls],
                         [dict(auto_minutes=minutes, version=version)
                          for version, minutes in enumerate(INTERVALS)])

    def test_settings_accepts_optional_judgment_minutes(self):
        self.login()
        expected = []
        for index, judgment in enumerate(INTERVALS):
            data = {'auto_minutes': INTERVALS[index], 'version': index,
                    'judgment_minutes': judgment}
            status, _, body = self.call('/api/account-sync/settings', data)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), self.fake.result)
            expected.append((web.ROOT, 'settings', dict(data)))
        self.assertEqual(self.fake.calls, expected)
        self.assertEqual([message['payload'] for message in self.broker_calls],
                         [{'auto_minutes': INTERVALS[index], 'version': index,
                           'judgment_minutes': judgment}
                          for index, judgment in enumerate(INTERVALS)])
        # 旧请求原样转发，不补 judgment_minutes。
        old = {'auto_minutes': 5, 'version': 77}
        self.assertEqual(self.call('/api/account-sync/settings', old)[0], 200)
        self.assertEqual(self.fake.calls[-1], (web.ROOT, 'settings', old))

    def test_settings_rejects_invalid_judgment_minutes(self):
        self.login()
        bad = [{'auto_minutes': 0, 'version': 0, 'judgment_minutes': 5, 'extra': 1},
               {'auto_minutes': 0, 'version': 0, 'judgment_minutes': 5,
                'note': 'TOP-SECRET-JUDGMENT'}]
        for value in (-1, 2, 3, 4, 10, 59, 61, True, False, 0.0, 1.0, '5', None, [], {}):
            bad.append({'auto_minutes': 0, 'version': 0, 'judgment_minutes': value})
        for data in bad:
            with self.subTest(data=data):
                status, _, body = self.call('/api/account-sync/settings', data)
                self.assertEqual(status, 400)
                self.assertNotIn(b'TOP-SECRET-JUDGMENT', body)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.broker_calls, [])

    def test_query_parameters_are_rejected(self):
        self.login()
        cases = [('/api/account-sync?auto_minutes=1', None),
                 ('/api/account-sync?', None),
                 ('/api/account-sync/refresh?force=1', {}),
                 ('/api/account-sync/settings?version=1',
                  {'auto_minutes': 0, 'version': 0})]
        for path, data in cases:
            with self.subTest(path=path):
                status, _, _ = self.call(path, data)
                self.assertEqual(status, 400)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.broker_calls, [])

    def test_get_with_body_is_rejected(self):
        self.login()
        status, _, _ = self.call('/api/account-sync', raw='{}', method='GET')
        self.assertEqual(status, 400)
        self.assertEqual(self.fake.calls, [])

    def test_refresh_rejects_extra_fields(self):
        self.login()
        bad = [{'force': True}, {'x': 'TOP-SECRET-REFRESH'}, {'auto_minutes': 0},
               {'version': 0}, {'version': 0, 'extra': None}]
        for data in bad:
            with self.subTest(data=data):
                status, _, body = self.call('/api/account-sync/refresh', data)
                self.assertEqual(status, 400)
                self.assertNotIn(b'TOP-SECRET-REFRESH', body)
        for raw in ('null', '[]', '"x"'):
            with self.subTest(raw=raw):
                self.assertEqual(self.call('/api/account-sync/refresh', raw=raw)[0], 400)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.broker_calls, [])

    def test_settings_rejects_invalid_or_extra_fields(self):
        self.login()
        bad = [{'auto_minutes': 0}, {'version': 0},
               {'auto_minutes': 0, 'version': 0, 'extra': 1},
               {'auto_minutes': 0, 'version': 0, 'note': 'TOP-SECRET-SETTINGS'},
               {'auto_minutes': 1, 'version': 0, 'extra': None}]
        for value in (-1, 2, 3, 4, 10, 59, 61, True, False, 0.0, 1.0, '5', None, []):
            bad.append({'auto_minutes': value, 'version': 0})
        for value in ('0', 0.0, True, False, None, [], {}):
            bad.append({'auto_minutes': 0, 'version': value})
        for data in bad:
            with self.subTest(data=data):
                status, _, body = self.call('/api/account-sync/settings', data)
                self.assertEqual(status, 400)
                self.assertNotIn(b'TOP-SECRET-SETTINGS', body)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.broker_calls, [])

    def test_wrong_method_or_path_is_not_found(self):
        self.login()
        self.assertEqual(self.call('/api/account-sync', {})[0], 404)
        self.assertEqual(self.call('/api/account-sync/refresh')[0], 404)
        self.assertEqual(self.call('/api/account-sync/settings')[0], 404)
        self.assertEqual(self.call('/api/account-sync/other', {})[0], 404)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.broker_calls, [])

    def test_broker_failure_is_503_without_detail(self):
        self.login()
        with patch.object(web, 'request_broker',
                          side_effect=OSError('TOP-SECRET-BROKER')):
            status, _, body = self.call('/api/account-sync')
        self.assertEqual(status, 503)
        self.assertNotIn(b'TOP-SECRET-BROKER', body)

    def test_handle_failure_is_conflict_without_echo(self):
        self.login()
        self.fake.error = ValueError('账号同步设置已更新，请刷新后重试')
        status, _, body = self.call('/api/account-sync/settings',
                                    {'auto_minutes': 5, 'version': 9})
        self.assertEqual(status, 409)
        self.assertNotIn(b'version', body)
        self.fake.error = ValueError('TOP-SECRET-HANDLE')
        status, _, body = self.call('/api/account-sync/refresh', {})
        self.assertEqual(status, 409)
        self.assertNotIn(b'TOP-SECRET-HANDLE', body)

    def test_operation_branch_validates_fixed_actions_and_payloads(self):
        invalid = [
            {'op': 'account_sync', 'action': 'delete', 'payload': {}},
            {'op': 'account_sync', 'action': 'read', 'payload': {'x': 1}},
            {'op': 'account_sync', 'action': 'refresh', 'payload': {'x': 1}},
            {'op': 'account_sync', 'action': 'settings',
             'payload': {'auto_minutes': 2, 'version': 0}},
            {'op': 'account_sync', 'action': 'settings',
             'payload': {'auto_minutes': 5, 'version': '1'}},
            {'op': 'account_sync', 'action': 'settings', 'payload': {'auto_minutes': 5}},
            {'op': 'account_sync', 'action': 'settings',
             'payload': {'auto_minutes': 5, 'version': 0, 'judgment_minutes': 2}},
            {'op': 'account_sync', 'action': 'settings',
             'payload': {'auto_minutes': 5, 'version': 0, 'judgment_minutes': 5,
                         'extra': 1}},
            {'op': 'account_sync', 'action': 'read', 'payload': None},
            {'op': 'account_sync', 'action': 'read'},
        ]
        for message in invalid:
            with self.subTest(message=message):
                with self.assertRaises(ValueError):
                    web.operation(message)
        self.assertEqual(self.fake.calls, [])
        result = web.operation({'op': 'account_sync', 'action': 'read', 'payload': {}})
        self.assertEqual(result, self.fake.result)
        self.assertEqual(self.fake.calls, [(web.ROOT, 'read', {})])
        result = web.operation({'op': 'account_sync', 'action': 'settings',
                                'payload': {'auto_minutes': 5, 'version': 0,
                                            'judgment_minutes': 30}})
        self.assertEqual(result, self.fake.result)
        self.assertEqual(self.fake.calls[-1], (web.ROOT, 'settings',
                                               {'auto_minutes': 5, 'version': 0,
                                                'judgment_minutes': 30}))

    def test_missing_account_sync_dependency_fails_closed(self):
        self.login()
        with patch.dict(sys.modules, {'relay.account_sync': None}):
            status, _, body = self.call('/api/account-sync')
        self.assertEqual(status, 503)
        self.assertNotIn(b'account_sync', body)


if __name__ == '__main__':
    unittest.main()
