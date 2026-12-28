"""relay.webconfig 的离线测试：只用临时合成夹具，不读取真实配置或密钥。"""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from concurrent.futures import ThreadPoolExecutor
import threading
import tomllib
import unittest
from unittest import mock

from relay import settings, webconfig

ROOT = Path(__file__).resolve().parents[1]
BASE_TEXT = (ROOT / 'deploy' / 'relay.toml').read_text(encoding='utf-8')


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class WebConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.directory = self.root / 'etc'
        self.directory.mkdir()
        self.config = self.directory / 'relay.toml'
        self.config.write_text(BASE_TEXT, encoding='utf-8')
        self.repo = self.make_repo('project')

    def make_repo(self, name):
        path = self.root / name
        (path / '.git').mkdir(parents=True)
        return path

    def values(self):
        return webconfig.read_config(self.directory)['values']

    def save(self, values=None, confirm=False):
        current = webconfig.read_config(self.directory)
        if values is None:
            values = current['values']
        return webconfig.save_config(self.directory, values, current['version'], confirm=confirm)

    def write_key(self, mode=0o600, content=b'test-key-material'):
        path = self.directory / 'upstream.key'
        if content:
            content = self.values()['api_base_url'].encode() + b'\n' + content + b'\n'
        path.write_bytes(content)
        os.chmod(path, mode)
        return path

    def assert_chinese_error(self, fn):
        with self.assertRaises(ValueError) as caught:
            fn()
        message = str(caught.exception)
        self.assertRegex(message, r'[\u4e00-\u9fff]')
        return message

    def test_read_shape_version_and_defaults(self):
        raw = self.config.read_bytes()
        result = webconfig.read_config(self.directory)
        self.assertEqual(set(result), {'version', 'values', 'key_ready'})
        self.assertEqual(result['version'], digest(raw))
        self.assertEqual(list(result['values']), list(webconfig.FIELDS))
        self.assertEqual(result['values'], {
            'enabled': False, 'public_repositories': [], 'local_limit': 1,
            'session_seconds': 2700, 'model': 'your-model-id',
            'handoff_at': 78, 'stop_at': 80, 'warn_tokens': 180000,
            'stop_tokens': 200000, **webconfig.DEFAULTS,
        })
        self.assertIs(result['key_ready'], False)
        self.assertNotIn('image', result['values'])
        self.assertEqual(self.config.read_bytes(), raw)  # 读不改变文件

    def test_interruption_retries_default_and_strict_bounds(self):
        self.assertEqual(settings.DEFAULTS['interruption_retries'], 3)
        self.assertEqual(settings.RANGES['interruption_retries'], (0, 20))
        self.assertIn('interruption_retries', settings.FIELDS)
        self.assertNotIn('max_sessions', settings.FIELDS)
        self.assertNotIn('max_sessions', settings.RANGES)
        parsed = tomllib.loads(BASE_TEXT)
        self.assertEqual(parsed['interruption_retries'], 3)
        self.assertNotIn('max_sessions', parsed)

        for good in (0, 20):
            values = self.values()
            values['interruption_retries'] = good
            result = self.save(values)
            self.assertEqual(result['values']['interruption_retries'], good)

        snapshot = self.config.read_bytes()
        for bad in (-1, 21):
            values = self.values()
            values['interruption_retries'] = bad
            self.assert_chinese_error(lambda v=values: self.save(v))
            self.assertEqual(self.config.read_bytes(), snapshot)

    def test_legacy_config_ignores_and_drops_max_sessions(self):
        lines = [line for line in BASE_TEXT.splitlines()
                 if not line.startswith('interruption_retries')]
        legacy = '\n'.join(lines) + '\n'
        legacy = legacy.replace('local_limit = 1', 'local_limit = 4')
        legacy = legacy.replace('session_seconds = 2700\n',
                                'session_seconds = 2700\nmax_sessions = 99\n')
        self.config.write_text(legacy, encoding='utf-8')

        before = self.values()
        self.assertNotIn('max_sessions', before)
        self.assertEqual(before['interruption_retries'], 3)
        self.assertEqual(before['local_limit'], 4)
        self.assertEqual(before['session_seconds'], 2700)

        result = self.save(before)
        after_text = self.config.read_text(encoding='utf-8')
        after = tomllib.loads(after_text)
        self.assertNotIn('max_sessions', after)
        self.assertNotIn('max_sessions', after_text)
        self.assertEqual(after['interruption_retries'], 3)
        self.assertEqual(after['local_limit'], 4)
        self.assertEqual(after['session_seconds'], 2700)
        self.assertEqual(result['values'], before)

    def test_empty_key_is_unavailable(self):
        self.write_key(content=b'')
        self.assertFalse(webconfig.read_config(self.directory)['key_ready'])

    def test_key_ready_checks_permissions_without_exposing_content(self):
        secret = b'TOP-SECRET-KEY-VALUE'
        key = self.write_key(mode=0o644, content=secret)
        self.assertIs(webconfig.read_config(self.directory)['key_ready'], False)

        os.chmod(key, 0o600)
        result = webconfig.read_config(self.directory)
        self.assertIs(result['key_ready'], True)
        self.assertNotIn('TOP-SECRET', json.dumps(result, ensure_ascii=False))

        for mode in (0o640, 0o604, 0o660, 0o666):
            os.chmod(key, mode)
            self.assertIs(webconfig.read_config(self.directory)['key_ready'], False,
                          hex(mode))
        os.chmod(key, 0o600)

        if os.geteuid() == 0:
            os.chown(key, 65534, 65534)
            self.assertIs(webconfig.read_config(self.directory)['key_ready'], False)
            os.chown(key, 0, 0)

        real = self.root / 'real.key'
        real.write_bytes(b'x')
        os.chmod(real, 0o600)
        key.unlink()
        key.symlink_to(real)
        self.assertIs(webconfig.read_config(self.directory)['key_ready'], False)

    def test_read_rejects_missing_malformed_or_out_of_range_config(self):
        missing = self.root / 'missing'
        missing.mkdir()
        self.assert_chinese_error(lambda: webconfig.read_config(missing))

        self.config.write_bytes(b'enabled = ')
        self.assert_chinese_error(lambda: webconfig.read_config(self.directory))

        self.config.write_bytes(b'\xff\xfe')
        self.assert_chinese_error(lambda: webconfig.read_config(self.directory))

        self.config.write_text(BASE_TEXT.replace('local_limit = 1', 'local_limit = 99'))
        self.assert_chinese_error(lambda: webconfig.read_config(self.directory))

        missing_field = BASE_TEXT.replace('model = "your-model-id"\n', '')
        self.config.write_text(missing_field)
        self.assert_chinese_error(lambda: webconfig.read_config(self.directory))

    def test_save_preserves_other_content_and_backup(self):
        text = BASE_TEXT.replace('image = ', '# 手写说明：不要删除这一行\nimage = ', 1)
        text += '\nunknown_setting = "保留"\n\n[extra]\nvalue = 7\n'
        self.config.write_text(text, encoding='utf-8')
        os.chmod(self.config, 0o644)
        before = self.config.read_bytes()

        values = self.values()
        values.update(local_limit=4, session_seconds=600, warn_tokens=100000)
        result = self.save(values)

        after = self.config.read_bytes()
        after_text = after.decode('utf-8')
        self.assertEqual(result['version'], digest(after))
        self.assertEqual(result['values'], values)
        self.assertEqual(set(result), {'version', 'values', 'key_ready'})
        self.assertIs(result['key_ready'], False)

        parsed = tomllib.loads(after_text)
        self.assertEqual(parsed['local_limit'], 4)
        self.assertEqual(parsed['session_seconds'], 600)
        self.assertEqual(parsed['warn_tokens'], 100000)
        self.assertEqual(parsed['image'],
                         tomllib.loads(BASE_TEXT)['image'])
        self.assertEqual(parsed['unknown_setting'], '保留')
        self.assertEqual(parsed['extra'], {'value': 7})
        self.assertIn('# 手写说明：不要删除这一行', after_text)
        self.assertIn('# Closed on installation.', after_text)

        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)
        backup_dir = self.directory / 'backups'
        backups = list(backup_dir.iterdir())
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), before)
        self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(backup_dir.stat().st_mode), 0o700)
        self.assertFalse([p for p in self.directory.iterdir() if p.name.endswith('.tmp')])

    def test_save_rejects_stale_version_without_touching_file(self):
        current = webconfig.read_config(self.directory)
        changed = dict(current['values'], local_limit=2)
        self.save(changed)  # 另一个写入者先改了一次

        before = self.config.read_bytes()
        with self.assertRaises(ValueError) as caught:
            webconfig.save_config(self.directory, changed, current['version'])
        self.assertIn('版本', str(caught.exception))
        self.assertEqual(self.config.read_bytes(), before)

    def test_validation_rejects_bad_types_and_ranges(self):
        bad_cases = []
        for field in ('local_limit', 'interruption_retries', 'session_seconds',
                      'handoff_at', 'stop_at', 'warn_tokens', 'stop_tokens'):
            for bad in (True, 1.0, '1', None):
                bad_cases.append({field: bad})
        for bad in (1, 0, 'true', None):
            bad_cases.append({'enabled': bad})
        for bad in ('bad model', 1, None):
            bad_cases.append({'model': bad})
        for bad in ('/tmp/nope', [1], [None], None):
            bad_cases.append({'public_repositories': bad})
        for change in ({'local_limit': 0}, {'local_limit': 33},
                       {'interruption_retries': -1}, {'interruption_retries': 21},
                       {'session_seconds': 59}, {'session_seconds': 7201},
                       {'handoff_at': 0}, {'handoff_at': 80}, {'stop_at': 81},
                       {'stop_at': 78}, {'warn_tokens': 0}, {'warn_tokens': 200000},
                       {'stop_tokens': 200001}, {'stop_tokens': 180000}):
            bad_cases.append(change)

        for change in bad_cases:
            with self.subTest(change=change):
                values = self.values()
                values.update(change)
                self.assert_chinese_error(lambda v=values: self.save(v))
                self.assertEqual(self.config.read_bytes(), BASE_TEXT.encode('utf-8'))

        values = self.values()
        del values['model']
        self.assert_chinese_error(lambda: self.save(values))

        values = self.values()
        values['image'] = 'sha256:evil'
        self.assert_chinese_error(lambda: self.save(values))

        values = self.values()
        values['upstream_key'] = 'secret'
        self.assert_chinese_error(lambda: self.save(values))

        values = self.values()
        values['max_sessions'] = 1
        self.assert_chinese_error(lambda: self.save(values))

        self.assertEqual(self.config.read_bytes(), BASE_TEXT.encode('utf-8'))

    def test_repository_paths_must_be_canonical_git_directories(self):
        values = self.values()
        values['public_repositories'] = [str(self.repo)]
        saved = self.save(values)
        self.assertEqual(saved['values']['public_repositories'], [str(self.repo)])

        def assert_bad(path):
            with self.subTest(path=str(path)):
                values = self.values()
                values['public_repositories'] = [str(path)]
                self.assert_chinese_error(lambda: self.save(values))

        assert_bad('relative/repo')
        assert_bad(str(self.repo) + '/')
        assert_bad(str(self.root / 'project' / '..' / 'project'))
        assert_bad('/')
        assert_bad('/etc')
        assert_bad('/usr/local/project')
        assert_bad('/var/lib/project')
        assert_bad(str(self.root / 'nonexistent'))
        assert_bad(str(self.root / 'project' / 'missing'))

        link = self.root / 'link'
        link.symlink_to(self.repo)
        assert_bad(link)

        not_repo = self.root / 'notrepo'
        not_repo.mkdir()
        assert_bad(not_repo)

        fake = self.root / 'fakegit'
        fake.mkdir()
        (fake / '.git').write_text('gitdir: /elsewhere')
        assert_bad(fake)

        gitlink = self.root / 'gitlink'
        gitlink.mkdir()
        (gitlink / '.git').symlink_to(self.repo / '.git')
        assert_bad(gitlink)

        secret = self.make_repo('.ssh/project')
        assert_bad(secret)
        secret2 = self.make_repo('id_rsa/project')
        assert_bad(secret2)
        inside = self.make_repo('etc/inside')
        assert_bad(inside)

        fake_home = self.root / 'fakehome' / 'person'
        (fake_home / '.git').mkdir(parents=True)
        with mock.patch.object(webconfig, '_home_dirs', return_value={str(fake_home)}):
            assert_bad(fake_home)

        values = self.values()
        values['public_repositories'] = [str(self.repo), str(self.repo)]
        self.assert_chinese_error(lambda: self.save(values))

    def test_placeholder_model_cannot_be_enabled(self):
        self.write_key(mode=0o600)
        with self.assertRaisesRegex(ValueError, '模型'):
            self.save(dict(self.values(), enabled=True), confirm=True)
        self.assertFalse(self.values()['enabled'])

    def test_enable_requires_confirm_valid_key_and_optional_whitelist(self):
        values = self.values()
        values.update(enabled=True, model='test-model')
        values['public_repositories'] = [str(self.repo)]

        message = self.assert_chinese_error(lambda: self.save(values))
        self.assertIn('确认', message)

        message = self.assert_chinese_error(lambda: self.save(values, confirm=True))
        self.assertIn('密钥', message)

        self.write_key(mode=0o644)
        self.assert_chinese_error(lambda: self.save(values, confirm=True))

        os.chmod(self.directory / 'upstream.key', 0o600)
        result = self.save(values, confirm=True)
        self.assertTrue(result['values']['enabled'])
        self.assertTrue(result['key_ready'])

        # 关闭不需要确认
        values = self.values()
        values['enabled'] = False
        self.save(values)

        # 空白仓库列表也能开启：仍需确认，密钥就绪时成功
        values = self.values()
        values.update(enabled=True, model='test-model')
        values['public_repositories'] = []
        self.assertIn('确认', self.assert_chinese_error(lambda: self.save(values)))
        result = self.save(values, confirm=True)
        self.assertTrue(result['values']['enabled'])
        self.assertEqual(result['values']['public_repositories'], [])
        self.assertTrue(result['key_ready'])

    def test_empty_whitelist_enable_still_requires_ready_key(self):
        values = self.values()
        values.update(enabled=True, model='test-model')
        values['public_repositories'] = []

        message = self.assert_chinese_error(lambda: self.save(values, confirm=True))
        self.assertIn('密钥', message)
        self.assertFalse(self.values()['enabled'])

        self.write_key(mode=0o644)
        self.assert_chinese_error(lambda: self.save(values, confirm=True))
        self.assertFalse(self.values()['enabled'])

        os.chmod(self.directory / 'upstream.key', 0o600)
        result = self.save(values, confirm=True)
        self.assertTrue(result['values']['enabled'])
        self.assertEqual(result['values']['public_repositories'], [])
        self.assertTrue(result['key_ready'])

    def test_expand_whitelist_while_enabled_requires_confirm(self):
        self.write_key()
        values = self.values()
        values.update(enabled=True, model='test-model')
        values['public_repositories'] = [str(self.repo)]
        self.save(values, confirm=True)

        second = self.make_repo('second')
        values = self.values()
        values['public_repositories'] = [str(self.repo), str(second)]
        self.assertIn('确认', self.assert_chinese_error(lambda: self.save(values)))
        result = self.save(values, confirm=True)
        self.assertEqual(result['values']['public_repositories'],
                         [str(self.repo), str(second)])

        # 缩小白名单 / 关闭开关不需要确认
        values = self.values()
        values['public_repositories'] = [str(self.repo)]
        self.save(values)
        values = self.values()
        values['enabled'] = False
        self.save(values)

    def test_disabled_whitelist_edit_needs_no_confirm(self):
        values = self.values()
        values['public_repositories'] = [str(self.repo)]
        result = self.save(values)
        self.assertEqual(result['values']['public_repositories'], [str(self.repo)])

    def test_confirm_must_be_a_real_bool(self):
        current = webconfig.read_config(self.directory)
        with self.assertRaises(ValueError):
            webconfig.save_config(self.directory, current['values'],
                                  current['version'], confirm=1)

    def test_ordinary_save_never_rewrites_or_returns_key(self):
        key = self.write_key(content=b'UNIQUE-SECRET-KEY-MATERIAL')
        before = key.read_bytes()
        stat_before = key.stat()

        result = webconfig.read_config(self.directory)
        self.assertNotIn('UNIQUE-SECRET', json.dumps(result, ensure_ascii=False))

        values = self.values()
        values['local_limit'] = 2
        self.save(values)
        self.assertEqual(key.read_bytes(), before)
        self.assertEqual(key.stat().st_ino, stat_before.st_ino)
        self.assertEqual(key.stat().st_mtime_ns, stat_before.st_mtime_ns)

    def test_concurrent_saves_have_one_winner_and_one_conflict(self):
        current = webconfig.read_config(self.directory)
        version = current['version']
        barrier = threading.Barrier(2)

        def attempt(limit):
            values = dict(current['values'])
            values['local_limit'] = limit
            barrier.wait(timeout=5)
            try:
                return ('ok', webconfig.save_config(self.directory, values, version))
            except ValueError as exc:
                return ('err', str(exc))

        with ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(attempt, (2, 3)))

        ok = [item[1] for item in outcomes if item[0] == 'ok']
        errors = [item[1] for item in outcomes if item[0] == 'err']
        self.assertEqual(len(ok), 1)
        self.assertEqual(len(errors), 1)
        self.assertIn('版本', errors[0])
        final = webconfig.read_config(self.directory)
        self.assertEqual(final['values']['local_limit'], ok[0]['values']['local_limit'])


if __name__ == '__main__':
    unittest.main()
