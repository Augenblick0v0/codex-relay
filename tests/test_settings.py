"""Exercise the settings boundary using only temporary files and fake values."""
from pathlib import Path
import json
import stat
import tempfile
import unittest
from unittest.mock import patch
from relay import engine, settings, store, webconfig


class Settings(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'config'
        self.root.mkdir()
        self.conf = self.root / 'relay.toml'
        self.key = self.root / 'upstream.key'
        self.conf.write_bytes(Path('deploy/relay.toml').read_bytes())
        for module in (engine, store):
            ctx = patch.object(module, 'CONF', self.root)
            ctx.start()
            self.addCleanup(ctx.stop)

    def read(self):
        return webconfig.read_config(self.root)

    def save(self, *, secret='', clear=False, confirm=True, **values):
        state = self.read()
        return webconfig.save_config(self.root, {**state['values'], **values},
                                     state['version'], confirm, secret, clear)

    def test_legacy_upgrade_and_readback(self):
        legacy = self.conf.read_text().split('# HTTPS')[0]
        self.conf.write_text(legacy + '[extras]\nnote="kept"\n')
        self.assertEqual(store.config()['api_timeout'], 180)
        self.assertEqual(self.conf.read_text(), legacy + '[extras]\nnote="kept"\n')
        demo = 'synthetic-123'
        updated = self.save(secret=demo, model='org/Custom-9',
                            api_base_url='https://vendor.example/v1/responses',
                            max_output_tokens=12345, reasoning_effort='high',
                            cpu_limit=2.25, memory_mb=2048, tmp_mb=512,
                            verify_seconds=500, account_interval=90, cooldown_seconds=720)
        cfg = store.config()
        self.assertEqual(cfg['extras'], {'note':'kept'})
        self.assertEqual(cfg['api_base_url'], 'https://vendor.example/v1')
        self.assertEqual(settings.extract(cfg), updated['values'])
        self.assertEqual(engine.key_material(cfg), 'synthetic-123')
        self.assertTrue(updated['key_ready'])
        self.assertEqual(self.read(), updated)
        self.assertEqual(stat.S_IMODE(self.key.stat().st_mode), 0o600)
        self.assertNotIn('synthetic-123', json.dumps(updated))
        for file in [self.conf, *(self.root/'backups').iterdir()]:
            self.assertNotIn('synthetic-123', file.read_text())

    def test_versioned_rotation_and_clear(self):
        first = self.save(secret='fixture-one')
        second = self.save(secret='fixture-two')
        self.assertNotEqual(first['version'], second['version'])
        with self.assertRaisesRegex(ValueError, '版本'):
            webconfig.save_config(self.root, first['values'], first['version'], True, '', True)
        self.save(max_output_tokens=500)
        self.assertEqual(engine.key_material(store.config()), 'fixture-two')
        with self.assertRaises(ValueError):
            self.save(clear=True, confirm=False)
        self.assertFalse(self.save(clear=True)['key_ready'])
        self.assertFalse(self.key.exists())

    def test_invalid_key_is_not_reflected(self):
        for secret in [True, None, 'bad key', 'bad\nkey', 'bad界', 'bad'*2000]:
            with self.assertRaises(ValueError) as err:
                self.save(secret=secret)
            self.assertNotIn('bad', str(err.exception))
        for kw in [dict(secret='fixture',confirm=False),dict(clear=True,secret='fixture'),
                   dict(clear='true'),dict(api_base_url='https://other.example', confirm=False)]:
            with self.assertRaises(ValueError):
                self.save(**kw)
        self.assertFalse(self.key.exists())

    def test_address_binding_and_stale_snapshot(self):
        self.save(secret='original')
        old = store.config()
        dest = 'https://other.example/v1'
        for secret in ('', 'original'):
            with self.assertRaises(ValueError):
                self.save(api_base_url=dest,secret=secret)
        self.save(api_base_url=dest,secret='replacement')
        with self.assertRaises(ValueError):
            engine.key_material(old)
        self.assertEqual(engine.key_material(store.config()), 'replacement')
        self.conf.write_text(self.conf.read_text().replace(dest,settings.DEFAULT_BASE))
        self.assertFalse(self.read()['key_ready'])
        with self.assertRaises(ValueError):
            engine.key_material(store.config())

    def test_address_change_with_clear(self):
        self.key.write_text('legacy')
        self.key.chmod(0o600)
        self.assertEqual(store.config()['api_base_url'], 'https://api.pirten.com/v1')
        with self.assertRaises(ValueError):
            engine.key_material(store.config())
        self.conf.write_text(self.conf.read_text().split('# HTTPS')[0])
        self.assertEqual(store.config()['api_base_url'], 'https://free.pirten.com/v1')
        self.assertEqual(engine.key_material(store.config()),'legacy')
        result = self.save(api_base_url='https://vendor.example',clear=True)
        self.assertFalse(result['key_ready'])
        self.assertFalse(self.key.exists())

    def test_clear_requires_disabled(self):
        repo = self.root.parent / 'sample'
        (repo/'.git').mkdir(parents=True)
        self.save(secret='synthetic',model='test-model',enabled=True,public_repositories=[str(repo)])
        with self.assertRaises(ValueError):
            self.save(clear=True)
        self.save(enabled=False,clear=True)
        self.assertFalse(store.config()['enabled'])

    def test_write_failure_restores_key(self):
        self.save(secret='first')
        original = self.conf.read_bytes()
        write = webconfig._atomic_write
        def injected(path, data):
            if path == self.conf:
                raise OSError('test')
            write(path, data)
        with patch.object(webconfig, '_atomic_write', side_effect=injected):
            with self.assertRaises(ValueError):
                self.save(secret='replacement', api_base_url='https://other.example')
        self.assertEqual(self.conf.read_bytes(), original)
        self.assertEqual(engine.key_material(store.config()), 'first')

    def test_web_and_daemon_ranges(self):
        for field, (low, high) in settings.RANGES.items():
            for bad in (low-1, high+1, True, None):
                with self.subTest(field=field,value=bad),self.assertRaises(ValueError):
                    self.save(**{field:bad})
        for values in [dict(cpu_limit=1.2),dict(cpu_limit=True), dict(cpu_limit=9),
                       dict(tmp_mb=1024), dict(reasoning_effort='other'),
                       dict(api_base_url='https://localhost'),dict(model='invalid model')]:
            with self.assertRaises(ValueError):
                self.save(**values)
        self.conf.write_text(self.conf.read_text().replace('api_timeout = 180','api_timeout = 999'))
        with self.assertRaises(ValueError):
            store.config()
