"""离线测试 T02：POST /api/vision 的 key_updates 批量密钥语义。

全部使用临时目录和合成密钥，不联网、不读取真实配置或凭证。
"""

import copy
import http.client
import json
from http.server import HTTPServer
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from relay import vision_config
from relay import web
from relay import webextras


SECRET_A = 'sk-alpha-111111'
SECRET_B = 'sk-bravo-222222'
SECRET_NEW = 'sk-charlie-333333'


def make_profile(defaults, profile_id='p1', url='https://vision.example.com/v1'):
    profile = copy.deepcopy(defaults)
    profile.update(id=profile_id, name='测试档案 ' + profile_id,
                   api_base_url=url, model='vision-test')
    return profile


class VisionKeyUpdatesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name) / 'conf'

    def profiles(self, view):
        return [make_profile(view['defaults'], 'p1'),
                make_profile(view['defaults'], 'p2', url='https://vision2.example.com/v1')]

    def values(self, view):
        values = copy.deepcopy(view['config']['values'])
        values['profiles'] = self.profiles(view)
        values['default_profile'] = 'p1'
        return values

    def base_view(self):
        view = webextras.vision_view(self.directory)
        return webextras.vision_save(
            self.directory, self.values(view), view['config']['version'],
            key_updates={'p1': SECRET_A, 'p2': SECRET_B})

    def assert_no_secret_files(self, *secrets):
        for path in Path(self.directory).rglob('*'):
            if path.is_file() and 'vision-keys' not in path.parts:
                text = path.read_text(errors='ignore')
                for secret in secrets:
                    self.assertNotIn(secret, text, str(path))

    def test_batch_sets_multiple_profiles(self):
        view = self.base_view()
        self.assertTrue(view['config']['key_ready']['p1'])
        self.assertTrue(view['config']['key_ready']['p2'])
        p1, p2 = view['config']['values']['profiles']
        self.assertEqual(vision_config.secret_for(self.directory, p1), SECRET_A)
        self.assertEqual(vision_config.secret_for(self.directory, p2), SECRET_B)
        self.assertNotIn(SECRET_A, json.dumps(view, ensure_ascii=False))
        self.assertNotIn(SECRET_B, json.dumps(view, ensure_ascii=False))
        self.assert_no_secret_files(SECRET_A, SECRET_B)
        self.assertNotIn('key_updates', json.dumps(view['history']))

    def test_empty_string_and_omitted_entry_keep_each_key(self):
        view = self.base_view()
        kept = webextras.vision_save(
            self.directory, view['config']['values'], view['config']['version'],
            key_updates={'p1': ''})
        self.assertTrue(kept['config']['key_ready']['p1'])
        self.assertTrue(kept['config']['key_ready']['p2'])
        kept2 = webextras.vision_save(
            self.directory, kept['config']['values'], kept['config']['version'], key_updates={})
        self.assertTrue(kept2['config']['key_ready']['p1'])
        self.assertTrue(kept2['config']['key_ready']['p2'])
        p1, p2 = kept2['config']['values']['profiles']
        self.assertEqual(vision_config.secret_for(self.directory, p1), SECRET_A)
        self.assertEqual(vision_config.secret_for(self.directory, p2), SECRET_B)

    def test_null_clears_only_the_named_profile(self):
        view = self.base_view()
        cleared = webextras.vision_save(
            self.directory, view['config']['values'], view['config']['version'],
            key_updates={'p2': None})
        self.assertTrue(cleared['config']['key_ready']['p1'])
        self.assertFalse(cleared['config']['key_ready']['p2'])
        self.assertFalse((self.directory / 'vision-keys' / 'p2.key').exists())
        self.assertTrue((self.directory / 'vision-keys' / 'p1.key').exists())

    def test_batch_can_set_clear_and_keep_together(self):
        view = self.base_view()
        saved = webextras.vision_save(
            self.directory, view['config']['values'], view['config']['version'],
            key_updates={'p1': SECRET_NEW, 'p2': None})
        self.assertTrue(saved['config']['key_ready']['p1'])
        self.assertFalse(saved['config']['key_ready']['p2'])
        p1 = saved['config']['values']['profiles'][0]
        self.assertEqual(vision_config.secret_for(self.directory, p1), SECRET_NEW)

    def test_clear_default_disables_vision_with_notice(self):
        view = self.base_view()
        enabled = webextras.vision_set_enabled(self.directory, True,
                                                 view['config']['version'])
        cleared = webextras.vision_save(
            self.directory, enabled['config']['values'], enabled['config']['version'],
            key_updates={'p1': None})
        self.assertFalse(cleared['config']['values']['enabled'])
        self.assertEqual(cleared.get('notice'), '已清除默认档案密钥并停用视觉识图')
        self.assertFalse(cleared['config']['key_ready']['p1'])

    def test_invalid_batch_is_rejected_before_any_write(self):
        view = webextras.vision_view(self.directory)
        values = self.values(view)
        before_history = view['history']
        with self.assertRaises(ValueError):
            webextras.vision_save(
                self.directory, values, view['config']['version'],
                key_updates={'p1': SECRET_A, 'p2': 'sk bad value'})
        after = webextras.vision_view(self.directory)
        self.assertFalse(after['config']['exists'])
        self.assertEqual(after['config']['values'], view['config']['values'])
        self.assertEqual(after['history'], before_history)
        self.assertFalse((self.directory / 'vision-keys' / 'p1.key').exists())

    def test_invalid_key_updates_shapes_are_rejected(self):
        view = self.base_view()
        bad_cases = [
            [], 'x', 7, True,
            {'p1': 7}, {'p1': True}, {'p1': ['x']}, {'p1': {'x': 'y'}},
            {'ghost': ''}, {'P1': SECRET_NEW}, {'p1': 'not a key'},
        ]
        for bad in bad_cases:
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(ValueError):
                    webextras.vision_save(
                        self.directory, view['config']['values'], view['config']['version'],
                        key_updates=bad)
        p1, p2 = view['config']['values']['profiles']
        self.assertEqual(vision_config.secret_for(self.directory, p1), SECRET_A)
        self.assertEqual(vision_config.secret_for(self.directory, p2), SECRET_B)

    def test_mixed_legacy_and_batch_forms_are_rejected(self):
        view = self.base_view()
        with self.assertRaisesRegex(ValueError, 'key_updates 不能与旧版单密钥字段混用'):
            webextras.vision_save(
                self.directory, view['config']['values'], view['config']['version'],
                api_key=SECRET_NEW, api_key_profile='p1',
                key_updates={'p1': SECRET_NEW})
        with self.assertRaisesRegex(ValueError, 'key_updates 不能与旧版单密钥字段混用'):
            webextras.vision_save(
                self.directory, view['config']['values'], view['config']['version'],
                clear_key_profile='p2', key_updates={'p1': SECRET_NEW})
        p1, p2 = view['config']['values']['profiles']
        self.assertEqual(vision_config.secret_for(self.directory, p1), SECRET_A)
        self.assertEqual(vision_config.secret_for(self.directory, p2), SECRET_B)

    def test_destination_change_requires_new_key_in_same_batch(self):
        view = self.base_view()
        values = copy.deepcopy(view['config']['values'])
        values['profiles'][0]['api_base_url'] = 'https://vision-new.example.com/v1'
        with self.assertRaisesRegex(ValueError, '更换视觉地址或协议必须同时填写新密钥'):
            webextras.vision_save(self.directory, values, view['config']['version'])
        with self.assertRaisesRegex(ValueError, '更换视觉地址或协议必须同时填写新密钥'):
            webextras.vision_save(self.directory, values, view['config']['version'],
                                  key_updates={'p1': None})
        saved = webextras.vision_save(self.directory, values, view['config']['version'],
                                      key_updates={'p1': SECRET_NEW})
        self.assertEqual(
            vision_config.secret_for(self.directory, saved['config']['values']['profiles'][0]),
            SECRET_NEW)

    def test_stale_version_conflict_does_not_apply_key_updates(self):
        view = self.base_view()
        with self.assertRaisesRegex(ValueError, '视觉配置已被修改'):
            webextras.vision_save(
                self.directory, view['config']['values'], 'stale-version',
                key_updates={'p1': SECRET_NEW})
        p1 = view['config']['values']['profiles'][0]
        self.assertEqual(vision_config.secret_for(self.directory, p1), SECRET_A)

    def test_write_failure_rolls_back_partial_key_writes(self):
        view = self.base_view()
        before = webextras.vision_view(self.directory)
        original = vision_config._write_key
        calls = []

        def flaky(directory, profile, secret):
            calls.append(profile['id'])
            if len(calls) == 2:
                raise OSError('simulated write failure')
            return original(directory, profile, secret)

        with patch.object(vision_config, '_write_key', side_effect=flaky):
            with self.assertRaises(OSError):
                webextras.vision_save(
                    self.directory, view['config']['values'], view['config']['version'],
                    key_updates={'p1': SECRET_NEW, 'p2': 'sk-delta-444444'})
        after = webextras.vision_view(self.directory)
        self.assertEqual(after['config']['values'], before['config']['values'])
        self.assertEqual(after['history'], before['history'])
        p1, p2 = after['config']['values']['profiles']
        self.assertEqual(vision_config.secret_for(self.directory, p1), SECRET_A)
        self.assertEqual(vision_config.secret_for(self.directory, p2), SECRET_B)
        self.assert_no_secret_files(SECRET_NEW, 'sk-delta-444444')

    def test_failed_first_save_leaves_no_config_or_key(self):
        view = webextras.vision_view(self.directory)
        values = self.values(view)
        with patch.object(vision_config, '_write_key', side_effect=OSError('simulated')):
            with self.assertRaises(OSError):
                webextras.vision_save(
                    self.directory, values, view['config']['version'],
                    key_updates={'p1': SECRET_A})
        after = webextras.vision_view(self.directory)
        self.assertFalse(after['config']['exists'])
        self.assertEqual(after['history'], [])
        self.assertFalse((self.directory / 'vision-keys').exists())


class VisionKeyUpdatesHTTPTests(unittest.TestCase):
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
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       args=(0.02,), daemon=True)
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

    def test_post_vision_with_key_updates_over_http(self):
        self.login()
        with patch.object(web, 'CONF', self.conf), patch.object(web, 'ROOT', self.root), \
                patch.object(web, 'request_broker', side_effect=web.operation):
            view = json.loads(self.call('/api/vision')[2])
            values = copy.deepcopy(view['config']['values'])
            values['profiles'] = [make_profile(view['defaults'], 'p1'),
                                  make_profile(view['defaults'], 'p2',
                                               url='https://vision2.example.com/v1')]
            values['default_profile'] = 'p1'
            status, _, body = self.call('/api/vision', {
                'values': values, 'version': view['config']['version'],
                'key_updates': {'p1': SECRET_A, 'p2': SECRET_B},
            })
            self.assertEqual(status, 200)
            self.assertNotIn(SECRET_A.encode(), body)
            self.assertNotIn(SECRET_B.encode(), body)
            after = json.loads(body)
            self.assertTrue(after['config']['key_ready']['p1'])
            self.assertTrue(after['config']['key_ready']['p2'])
            enabled = self.call('/api/vision/enabled', {
                'enabled': True, 'version': after['config']['version'],
            })
            self.assertEqual(enabled[0], 200)
            enabled_view = json.loads(enabled[2])
            cleared = self.call('/api/vision', {
                'values': enabled_view['config']['values'],
                'version': enabled_view['config']['version'],
                'key_updates': {'p1': None},
            })
            self.assertEqual(cleared[0], 200)
            cleared_view = json.loads(cleared[2])
            self.assertFalse(cleared_view['config']['values']['enabled'])
            self.assertEqual(cleared_view.get('notice'), '已清除默认档案密钥并停用视觉识图')

    def test_largest_batch_with_long_prompts_and_independent_keys(self):
        self.login()
        with patch.object(web, 'CONF', self.conf), patch.object(web, 'ROOT', self.root), \
                patch.object(web, 'request_broker', side_effect=web.operation):
            view = json.loads(self.call('/api/vision')[2])
            profiles = [
                dict(make_profile(view['defaults'], f'p{i}'),
                     prompt_template='图' * 3990 + '{question}')
                for i in range(8)
            ]
            keys = {p['id']: p['id'] + 'x' * 4094 for p in profiles}
            body = dict(values=dict(profiles=profiles), version=view['config']['version'],
                        key_updates=keys)
            self.assertGreater(len(web.encode(body)), web.MAX_BODY)
            status, _, reply = self.call('/api/vision', body)
            self.assertEqual(status, 200)
            self.assertEqual(len(json.loads(reply)['config']['profiles_ready']), 8)
            self.assertNotIn(b'x' * 128, reply)

    def test_unauthenticated_key_updates_do_not_write_any_key(self):
        view = webextras.vision_view(self.conf)
        values = copy.deepcopy(view['config']['values'])
        values['profiles'] = [make_profile(view['defaults'], 'p1')]
        values['default_profile'] = 'p1'
        status, _, _ = self.call('/api/vision', {
            'values': values, 'version': view['config']['version'],
            'key_updates': {'p1': SECRET_A},
        })
        self.assertEqual(status, 401)
        self.assertEqual(list(self.conf.iterdir()), [])

    def test_operation_passes_key_updates(self):
        view = webextras.vision_view(self.conf)
        values = copy.deepcopy(view['config']['values'])
        values['profiles'] = [make_profile(view['defaults'], 'p1')]
        values['default_profile'] = 'p1'
        with patch.object(web, 'CONF', self.conf), patch.object(web, 'ROOT', self.root):
            result = web.operation({
                'op': 'vision_save', 'values': values,
                'version': view['config']['version'],
                'key_updates': {'p1': SECRET_A},
            })
        self.assertTrue(result['config']['key_ready']['p1'])
        self.assertNotIn(SECRET_A, json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    unittest.main()
