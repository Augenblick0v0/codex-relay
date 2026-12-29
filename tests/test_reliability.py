"""Isolated scheduler and diff scanning regressions. No network or live state."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from relay import gateway, patchscan, workspace
from relay.store import Store
from tests.test_core import Fixture, seed, task


class Recovery(Fixture):
    def setUp(self):
        super().setUp()
        self.now = 10000
        clock = patch('relay.store.time.time', side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        spec = self.spec(task(), task('B', 'b.py'), task('C', 'c.py'))
        spec['paths'].append('c.py')
        self.run_id = self.db.submit(spec, self.cfg, gateway.check_text, seed)
        self.keys = [self.db.claim() for _ in range(3)]
        for key in self.keys:
            self.db.finish(key, 'blocked', 'http_503', interruption={'limit': 2})

    def test_one_probe_survives_restart_and_recovers_all_peers(self):
        self.assertIsNone(self.db.claim())
        self.db = Store(self.db.root)
        self.now += 10
        with ThreadPoolExecutor(4) as pool:
            claimed = list(pool.map(lambda _: self.db.claim(), range(4)))
        self.assertEqual(claimed.count(None), 3)
        self.assertIn(self.keys[0], claimed)
        self.db = Store(self.db.root)
        self.assertIsNone(self.db.claim())
        self.assertEqual([i['retries'] for i in self.db.show(self.run_id)['interruptions']], [1, 1])
        self.db.finish(self.keys[0], 'done', 'verified')
        self.assertEqual([self.db.claim(),self.db.claim()], self.keys[1:])

    def test_failed_probe_respects_retry_after_and_other_run_is_independent(self):
        self.now += 10
        probe = self.db.claim()
        self.db.finish(probe, 'blocked', 'http_503', interruption={'limit': 2, 'not_before': 10100})
        other = self.submit()
        self.assertEqual(self.db.claim(), (other, 'A'))
        self.now = 10099
        self.assertIsNone(self.db.claim())
        self.now += 1
        self.assertEqual(self.db.claim(), probe)
        self.db.finish(probe, 'blocked', 'http_503', interruption={'limit': 2})
        self.assertEqual(self.db.get(probe)['state'], 'paused')
        self.assertIsNone(self.db.claim())
        self.now += 40
        self.assertEqual(self.db.claim(), self.keys[1])
        self.assertIsNone(self.db.claim())

    def test_probe_released_on_crash_and_cancel(self):
        self.now += 10
        self.assertEqual(self.db.claim(), self.keys[0])
        self.db.recover()
        self.assertEqual(self.db.claim(), self.keys[1])
        self.assertIsNone(self.db.claim())
        self.db.cancel(self.run_id)
        with self.db.tx() as sql:
            self.assertIsNone(sql.execute('SELECT 1 FROM run_cooldowns').fetchone())
        self.assertIsNone(self.db.claim())

    def test_stale_finish_cannot_release_probe(self):
        self.now += 10
        probe = self.db.claim()
        self.db.finish(probe, 'done', 'verified', session=1)
        self.assertIsNone(self.db.claim())
        self.db.finish(probe, 'blocked', 'not_available', session=2)
        self.assertEqual(self.db.claim(), self.keys[1])

    def test_upgrade_does_not_mutate_old_jobs(self):
        history = self.db.show(self.run_id)
        with self.db.tx() as sql:
            sql.execute('DROP TABLE run_cooldowns')
        self.db = Store(self.db.root)
        self.assertEqual(self.db.show(self.run_id), history)


class PatchChecks(unittest.TestCase):
    def make_patch(self, old, new, extra=None):
        with tempfile.TemporaryDirectory() as d:
            base, work, diff = [Path(d)/p for p in ('base', 'work', 'review.patch')]
            base.mkdir()
            (base/'a.py').write_bytes(old.encode())
            shutil.copytree(base, work)
            (work/'a.py').write_bytes(new.encode())
            if extra is not None:
                (work/'b.py').write_text(extra)
            workspace.collect(base, work, diff, ['a.py','b.py'], lambda text: None)
            return diff.read_bytes().decode()

    def test_decorators_and_mixed_changes(self):
        for newline in ('\n', '\r\n', ''):
            diff = self.make_patch('@example.before'+newline, '@example.after'+newline,
                                   '@example.feature\ndef run(): pass\n')
            with self.assertRaisesRegex(gateway.Blocked, 'pii_email'):
                gateway.check_text(diff)
            patchscan.check_patch(diff)
        patchscan.check_patch('')

    def test_added_removed_context_and_metadata_checked(self):
        sample = 'test' + '@example.org'
        for old, new in (('ok', sample), (sample, 'ok'), (sample+'\na', sample+'\nb')):
            with self.assertRaisesRegex(patchscan.PatchRejected, 'pii_email'):
                patchscan.check_patch(self.make_patch(old, new))
        with self.assertRaisesRegex(patchscan.PatchRejected, 'pii_email'):
            patchscan.check_patch(self.make_patch('a','b').replace('a.py', sample))

    def test_source_signs_and_multiple_hunks(self):
        span = 'code\n' * 20
        diff = self.make_patch('---start\n'+span+'old', '+++start\n'+span+'+finish', '')
        seen = []
        patchscan.check_patch(diff, seen.append)
        self.assertTrue(any(s.startswith('+++start') for s in seen))
        self.assertTrue(any(s.startswith('---start') for s in seen))
        self.assertTrue(any(s.endswith('+finish') for s in seen))

    def test_malformed_fails_closed(self):
        good = self.make_patch('a\n','b\n')
        for invalid in ('arbitrary', 'diff --git a/b b/b\n', good[:-2], good+'+extra\n',
                        good.replace('@@ -1', '@@ -1,500'), good.replace('--- ', '*** '),
                        good.replace('+b\n', ' b\n'), good+'\x00\n'):
            with self.subTest(value=invalid), self.assertRaises(patchscan.PatchRejected):
                patchscan.check_patch(invalid)
