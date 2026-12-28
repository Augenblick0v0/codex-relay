"""离线测试 T10：视觉配置高级页与 Codex 版本页的 helper 与受保护路由。

全部使用临时合成夹具，不联网、不读取真实配置或密钥。
"""

import copy
import http.client
import json
from http.server import HTTPServer
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch
import uuid

from relay import vision_config
from relay import web
from relay import webextras


def make_profile(defaults, profile_id='p1', url='https://vision.example.com/v1', model='vision-test'):
    profile = copy.deepcopy(defaults)
    profile.update(id=profile_id, name='测试档案', api_base_url=url, model=model)
    return profile


class UpdateStatusTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def write_status(self, value):
        (self.root / 'update-status.json').write_text(json.dumps(value), encoding='utf-8')

    def test_missing_status_is_defensive(self):
        status = webextras.read_update_status(self.root)
        self.assertFalse(status['present'])
        self.assertIsNone(status['current'])
        self.assertEqual(status['usage'], {})
        self.assertEqual(status['problem'], '')

    def test_status_contract(self):
        self.write_status({
            'current': '0.9.0', 'previous': '0.8.0', 'latest': '0.10.0',
            'checked_at': 1700000000, 'verified': True, 'error': '',
            'usage': {'0.9.0': 42, '0.10.0': 3, 'bad': True, 'negative': -1},
        })
        status = webextras.read_update_status(self.root)
        self.assertTrue(status['present'])
        self.assertEqual(status['current'], '0.9.0')
        self.assertEqual(status['previous'], '0.8.0')
        self.assertEqual(status['latest'], '0.10.0')
        self.assertEqual(status['checked_at'], 1700000000)
        self.assertTrue(status['verified'])
        self.assertIsNone(status['error'])
        self.assertEqual(status['usage'], {'0.9.0': 42, '0.10.0': 3})
        self.assertEqual(status['problem'], '')

    def test_malformed_status_never_raises(self):
        (self.root / 'update-status.json').write_text('{ not json', encoding='utf-8')
        status = webextras.read_update_status(self.root)
        self.assertFalse(status['present'])
        self.assertIn('无效', status['problem'])

    def test_symlink_status_is_rejected(self):
        real = self.root / 'other.json'
        real.write_text('{"current": "x"}', encoding='utf-8')
        (self.root / 'update-status.json').symlink_to(real)
        status = webextras.read_update_status(self.root)
        self.assertFalse(status['present'])
        self.assertIn('类型无效', status['problem'])


class UpdateSettingsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name) / 'conf'
        self.directory.mkdir()

    def test_defaults_and_cas_save(self):
        view = webextras.read_updates(self.directory)
        self.assertFalse(view['exists'])
        self.assertEqual(view['settings'], webextras.UPDATE_DEFAULTS)
        self.assertEqual(view['actions'], [])
        with self.assertRaisesRegex(ValueError, '更新设置已被修改'):
            webextras.save_update_settings(self.directory, dict(webextras.UPDATE_DEFAULTS), 'stale')
        saved = webextras.save_update_settings(
            self.directory,
            {'automatic': True, 'auto_apply': True, 'interval_hours': 12},
            view['version'],
        )
        self.assertEqual(saved['settings'], {'automatic': True, 'auto_apply': True, 'interval_hours': 12})
        path = self.directory / 'updates.json'
        self.assertTrue(path.exists())
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        with self.assertRaisesRegex(ValueError, '更新设置已被修改'):
            webextras.save_update_settings(self.directory, dict(webextras.UPDATE_DEFAULTS), view['version'])

    def test_settings_validation(self):
        view = webextras.read_updates(self.directory)
        valid = dict(webextras.UPDATE_DEFAULTS)
        bad_values = [
            None,
            {**valid, 'extra': 1},
            {'automatic': False, 'auto_apply': False},
            {**valid, 'automatic': 1},
            {**valid, 'auto_apply': 'yes'},
            {**valid, 'interval_hours': 0},
            {**valid, 'interval_hours': 169},
            {**valid, 'interval_hours': True},
            {**valid, 'interval_hours': 1.5},
        ]
        for bad in bad_values:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    webextras.save_update_settings(self.directory, bad, view['version'])
        self.assertEqual(webextras.read_updates(self.directory)['settings'], webextras.UPDATE_DEFAULTS)

    def test_action_idempotent_by_uuid_and_cas(self):
        view = webextras.read_updates(self.directory)
        action_id = str(uuid.uuid4())
        first = webextras.request_update_action(self.directory, 'check', action_id, view['version'])
        self.assertFalse(first['duplicate'])
        self.assertEqual(first['requested']['status'], 'requested')
        self.assertEqual(first['requested']['action'], 'check')
        self.assertEqual(len(first['actions']), 1)
        self.assertNotEqual(first['version'], view['version'])

        again = webextras.request_update_action(self.directory, 'check', action_id, 'stale-version-is-ignored-for-replay')
        self.assertTrue(again['duplicate'])
        self.assertEqual(len(again['actions']), 1)

        with self.assertRaisesRegex(ValueError, '已用于其他操作'):
            webextras.request_update_action(self.directory, 'rollback', action_id, again['version'])
        with self.assertRaisesRegex(ValueError, '必须为 check 或 rollback'):
            webextras.request_update_action(self.directory, 'apply', str(uuid.uuid4()), again['version'])
        with self.assertRaisesRegex(ValueError, 'UUID'):
            webextras.request_update_action(self.directory, 'check', 'not-a-uuid', again['version'])
        with self.assertRaisesRegex(ValueError, '更新设置已被修改'):
            webextras.request_update_action(self.directory, 'check', str(uuid.uuid4()), view['version'])

        second = webextras.request_update_action(self.directory, 'rollback', str(uuid.uuid4()), again['version'])
        self.assertFalse(second['duplicate'])
        self.assertEqual([item['action'] for item in second['actions']], ['check', 'rollback'])

    def test_action_retention_keeps_newest_twenty(self):
        view = webextras.read_updates(self.directory)
        version = view['version']
        for _ in range(22):
            result = webextras.request_update_action(self.directory, 'check', str(uuid.uuid4()), version)
            version = result['version']
        final = webextras.read_updates(self.directory)
        self.assertEqual(len(final['actions']), webextras.UPDATE_ACTION_KEEP)
        self.assertEqual(final['actions'][-1]['requested_at'] is not None, True)


class VisionWrapperTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name) / 'conf'
        self.directory.mkdir()

    def empty_view(self):
        return webextras.vision_view(self.directory)

    def values_with_profile(self, view, **updates):
        profile = make_profile(view['defaults'])
        profile.update(updates)
        values = copy.deepcopy(view['config']['values'])
        values['profiles'] = [profile]
        values['default_profile'] = 'p1'
        return values

    def test_empty_view_shape_has_no_secret_material(self):
        view = self.empty_view()
        self.assertFalse(view['config']['exists'])
        self.assertEqual(view['config']['values'], {'enabled': False, 'default_profile': '', 'profiles': []})
        self.assertEqual(view['history'], [])
        self.assertEqual(view['allowlist'], [])
        self.assertEqual(view['allowlist_error'], '')
        self.assertIn('prompt_template', view['defaults'])
        self.assertIn('{question}', view['defaults']['prompt_template'])
        self.assertEqual(view['limits'], {'max_profiles': vision_config.MAX_PROFILES, 'history_keep': vision_config.HISTORY_KEEP})

    def test_key_is_write_only_and_clear_disables_default(self):
        view = self.empty_view()
        values = self.values_with_profile(view)
        saved = webextras.vision_save(
            self.directory, values, view['config']['version'],
            api_key='sk-test-only-value', api_key_profile='p1',
        )
        self.assertTrue(saved['config']['key_ready']['p1'])
        self.assertNotIn('sk-test-only-value', json.dumps(saved, ensure_ascii=False))
        self.assertNotIn('sk-test-only-value', (self.directory / 'vision.json').read_text(encoding='utf-8'))
        self.assertNotIn('sk-test-only-value', json.dumps(saved['history'], ensure_ascii=False))
        self.assertEqual(saved['config']['values']['profiles'][0]['api_base_url'], 'https://vision.example.com/v1')

        enabled = webextras.vision_set_enabled(self.directory, True, saved['config']['version'])
        self.assertTrue(enabled['config']['values']['enabled'])
        cleared = webextras.vision_save(
            self.directory, enabled['config']['values'], enabled['config']['version'],
            clear_key_profile='p1',
        )
        self.assertFalse(cleared['config']['values']['enabled'])
        self.assertFalse(cleared['config']['key_ready']['p1'])
        self.assertEqual(cleared.get('notice'), '已清除默认档案密钥并停用视觉识图')

    def test_enable_requires_ready_key(self):
        view = self.empty_view()
        values = self.values_with_profile(view)
        saved = webextras.vision_save(self.directory, values, view['config']['version'])
        self.assertFalse(saved['config']['key_ready']['p1'])
        with self.assertRaisesRegex(ValueError, '密钥尚未就绪'):
            webextras.vision_set_enabled(self.directory, True, saved['config']['version'])

    def test_destination_change_requires_new_key(self):
        view = self.empty_view()
        values = self.values_with_profile(view)
        saved = webextras.vision_save(
            self.directory, values, view['config']['version'],
            api_key='sk-first-only', api_key_profile='p1',
        )
        changed = copy.deepcopy(saved['config']['values'])
        changed['profiles'][0]['api_base_url'] = 'https://vision-alt.example.com/v1'
        with self.assertRaisesRegex(ValueError, '更换视觉地址或协议必须同时填写新密钥'):
            webextras.vision_save(self.directory, changed, saved['config']['version'])
        replaced = webextras.vision_save(
            self.directory, changed, saved['config']['version'],
            api_key='sk-second-only', api_key_profile='p1',
        )
        self.assertTrue(replaced['config']['key_ready']['p1'])
        self.assertNotIn('sk-second-only', json.dumps(replaced, ensure_ascii=False))

    def test_history_and_rollback_do_not_restore_secrets(self):
        view = self.empty_view()
        values = self.values_with_profile(view)
        saved = webextras.vision_save(
            self.directory, values, view['config']['version'],
            api_key='sk-history-only', api_key_profile='p1',
        )
        enabled = webextras.vision_set_enabled(self.directory, True, saved['config']['version'])
        history = enabled['history']
        self.assertTrue(history)
        rolled = webextras.vision_rollback(self.directory, history[0]['id'], enabled['config']['version'])
        self.assertFalse(rolled['config']['values']['enabled'])
        self.assertTrue(rolled['config']['key_ready']['p1'])
        self.assertNotIn('sk-history-only', json.dumps(rolled, ensure_ascii=False))
        with self.assertRaisesRegex(ValueError, '视觉配置已被修改'):
            webextras.vision_rollback(self.directory, history[0]['id'], enabled['config']['version'])


class WebRouteTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / 'root'
        self.conf = Path(self.temporary.name) / 'conf'
        self.root.mkdir()
        self.conf.mkdir()
        self.server = HTTPServer(('127.0.0.1', 0), web.Console)
        self.server.host = '127.0.0.1:' + str(self.server.server_port)
        self.server.auth = web.Auth(b'local fixture')
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.cookie = ''
        self.origin = 'https://' + self.server.host

    def call(self, path, data=None):
        client = http.client.HTTPConnection(self.server.host, timeout=3)
        headers = {
            'X-Relay-UI': '1', 'Content-Type': 'application/json',
            'Origin': self.origin, 'Cookie': self.cookie,
        }
        client.request(
            'GET' if data is None else 'POST', path,
            None if data is None else json.dumps(data), headers,
        )
        response = client.getresponse()
        content = response.read()
        client.close()
        return response.status, response.headers, content

    def login(self):
        status, headers, _ = self.call('/api/login', {'password': 'local fixture'})
        self.assertEqual(status, 200)
        self.cookie = headers['Set-Cookie'].split(';')[0]

    def test_new_routes_require_auth(self):
        for path in ('/api/vision', '/api/updates'):
            self.assertEqual(self.call(path)[0], 401)
        for path in ('/api/vision', '/api/vision/enabled', '/api/vision/rollback',
                     '/api/updates', '/api/updates/action'):
            self.assertEqual(self.call(path, {})[0], 401)

    def test_offline_vision_flow_over_http(self):
        self.login()
        with patch.object(web, 'CONF', self.conf), patch.object(web, 'ROOT', self.root), \
                patch.object(web, 'request_broker', side_effect=web.operation):
            status, _, body = self.call('/api/vision')
            self.assertEqual(status, 200)
            view = json.loads(body)
            self.assertFalse(view['config']['exists'])
            values = copy.deepcopy(view['config']['values'])
            profile = make_profile(view['defaults'])
            values['profiles'] = [profile]
            values['default_profile'] = 'p1'
            saved = self.call('/api/vision', {
                'values': values, 'version': view['config']['version'],
                'api_key': 'sk-http-only', 'api_key_profile': 'p1',
            })
            self.assertEqual(saved[0], 200)
            self.assertNotIn(b'sk-http-only', saved[2])
            after = json.loads(saved[2])
            self.assertTrue(after['config']['key_ready']['p1'])
            enabled = self.call('/api/vision/enabled', {
                'enabled': True, 'version': after['config']['version'],
            })
            self.assertEqual(enabled[0], 200)
            self.assertTrue(json.loads(enabled[2])['config']['values']['enabled'])
            hist = json.loads(enabled[2])['history']
            self.assertTrue(hist)
            rolled = self.call('/api/vision/rollback', {
                'snapshot_id': hist[0]['id'], 'version': json.loads(enabled[2])['config']['version'],
            })
            self.assertEqual(rolled[0], 200)
            self.assertFalse(json.loads(rolled[2])['config']['values']['enabled'])

    def test_offline_updates_flow_over_http(self):
        self.login()
        with patch.object(web, 'CONF', self.conf), patch.object(web, 'ROOT', self.root), \
                patch.object(web, 'request_broker', side_effect=web.operation):
            status, _, body = self.call('/api/updates')
            self.assertEqual(status, 200)
            view = json.loads(body)
            self.assertFalse(view['status']['present'])
            changed = self.call('/api/updates', {
                'values': {'automatic': True, 'auto_apply': False, 'interval_hours': 6},
                'version': view['version'],
            })
            self.assertEqual(changed[0], 200)
            after = json.loads(changed[2])
            self.assertEqual(after['settings']['interval_hours'], 6)
            action_id = str(uuid.uuid4())
            requested = self.call('/api/updates/action', {
                'action': 'check', 'action_id': action_id, 'version': after['version'],
            })
            self.assertEqual(requested[0], 200)
            answer = json.loads(requested[2])
            self.assertFalse(answer['duplicate'])
            self.assertEqual(answer['requested']['action_id'], action_id)
            replay = self.call('/api/updates/action', {
                'action': 'check', 'action_id': action_id, 'version': answer['version'],
            })
            self.assertEqual(replay[0], 200)
            self.assertTrue(json.loads(replay[2])['duplicate'])


if __name__ == '__main__':
    unittest.main()
