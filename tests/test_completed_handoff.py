"""Offline regressions for a completed DONE at the handoff reminder boundary.

A session that reaches the reminder threshold and answers DONE must remain a
normal done/verified result.  It keeps a five-section HANDOFF.md (work copy,
session handoff_ref, sealed collectable artifact) and queues no successor.
These tests use only a temporary fixture, the real engine.execute and
cli.dispatch, plus a local fake run/verify.  No network, container or host
configuration is touched.
"""
from pathlib import Path
import unittest

from relay import cli, coordination, engine
from tests.test_core import Fixture, task


class CompletedHandoffCase(Fixture):
    def claimed(self, **extra):
        item = task()
        item.update(extra)
        rid = self.submit(item)
        key = self.db.claim()
        sid = self.db.ledger.current_session(*key)['session_id']
        return rid, key, sid

    def delivered(self, key, sid, count, input_tokens=100):
        """Record fully delivered requests and matching job calls/tokens."""
        for _ in range(count):
            self.db.reserve(key, self.db.get(key)['session'], self.cfg['stop_at'])
            request = self.db.ledger.begin_request(sid)
            self.db.ledger.mark_request(request, sent=1)
            self.db.ledger.finish_request(
                request, terminal='complete', delivered=1,
                usage=dict(input_tokens=input_tokens, output_tokens=12,
                           total_tokens=input_tokens + 12),
                upstream_status=200, local_status=200)
        self.db.change(key, ('running',), tokens=input_tokens)
        rows = self.db.ledger.requests(sid)
        self.assertEqual(len(rows), count)
        for row in rows:
            self.assertEqual(row['sent'], 1)
            self.assertEqual(row['delivered'], 1)
            self.assertEqual(row['usage_verified'], 1)
            self.assertEqual(row['upstream_status'], 200)
            self.assertEqual(row['local_status'], 200)
            self.assertEqual(row['terminal'], 'complete')
        job = self.db.get(key)
        self.assertEqual(job['calls'], count)
        self.assertEqual(job['tokens'], input_tokens)
        return rows

    def run_done(self, report='DONE changed a.py; python3 -m unittest passed'):
        def done(db, key, cfg, secret, work, gate_dir, prompt):
            (work / 'a.py').write_text('x = 2\n')
            return 'done', report
        return done

    def verify_ok(self, seen):
        def verify(key, candidate, command, image):
            seen.append((key, Path(candidate).name, command))
            self.assertEqual(command, 'python3 -m unittest')
            self.assertIn('x = 2', (Path(candidate) / 'a.py').read_text())
            return 0
        return verify

    def assert_completed_handoff(self, rid, sid):
        entry = cli.dispatch(self.db, 'collect', {'run': rid})['jobs'][0]
        self.assertEqual(entry['state'], 'done')
        self.assertEqual(entry['session'], 1)
        self.assertIn('patch', entry)
        self.assertTrue(Path(entry['patch']).is_file())
        self.assertIn('+x = 2', Path(entry['patch']).read_text())
        self.assertIn('handoff', entry)
        note = Path(entry['handoff'])
        self.assertTrue(note.is_file())
        text = note.read_text()
        self.assertTrue(text.startswith('# HANDOFF\n'))
        self.assertEqual(text.count('## '), 5)
        self.assertIn('a.py', text)
        self.assertIn('python3 -m unittest', text)
        self.assertIn('exit 0', text)
        self.assertEqual(note.read_bytes(),
                         (note.parent / 'work' / 'HANDOFF.md').read_bytes())
        ref = self.db.ledger.session(sid).get('handoff_ref')
        self.assertTrue(ref)
        ref_path = Path(ref)
        if not ref_path.is_absolute():
            ref_path = self.db.root / ref_path
        self.assertEqual(ref_path.resolve(), note.resolve())
        self.assertEqual(len(self.db.ledger.sessions(run=rid, task='A')), 1)
        self.assertEqual(coordination.successors(self.db, sid), [])
        self.assertIsNone(self.db.claim())
        return entry

    def test_done_at_call_reminder_threshold_keeps_done_verified_and_handoff(self):
        self.cfg.update(handoff_at=2, stop_at=4, warn_tokens=1000, stop_tokens=2000)
        for mode in ('auto', 'manual'):
            for calls in (2, 3):  # exactly at the reminder and above it
                with self.subTest(mode=mode, calls=calls):
                    rid, key, sid = self.claimed(handoff_mode=mode)
                    self.delivered(key, sid, calls, input_tokens=100)
                    seen = []
                    state, why = engine.execute(
                        self.db, key, self.cfg, 'synthetic',
                        run=self.run_done(), verify=self.verify_ok(seen))
                    self.assertEqual((state, why), ('done', 'verified'))
                    self.db.finish(key, state, why)
                    self.assertEqual(len(seen), 1)
                    self.assert_completed_handoff(rid, sid)

    def test_done_at_context_warning_threshold_keeps_handoff(self):
        self.cfg.update(warn_tokens=100, stop_tokens=1000)
        for tokens in (100, 150):
            with self.subTest(tokens=tokens):
                rid, key, sid = self.claimed()
                self.delivered(key, sid, 1, input_tokens=tokens)
                self.assertLess(self.db.get(key)['calls'], self.cfg['handoff_at'])
                seen = []
                state, why = engine.execute(
                    self.db, key, self.cfg, 'synthetic',
                    run=self.run_done(), verify=self.verify_ok(seen))
                self.assertEqual((state, why), ('done', 'verified'))
                self.db.finish(key, state, why)
                self.assertEqual(len(seen), 1)
                self.assert_completed_handoff(rid, sid)

    def test_done_below_reminder_threshold_has_no_completed_handoff(self):
        self.cfg.update(handoff_at=2, stop_at=4, warn_tokens=1000, stop_tokens=2000)
        rid, key, sid = self.claimed()
        self.delivered(key, sid, 1, input_tokens=100)
        seen = []
        state, why = engine.execute(
            self.db, key, self.cfg, 'synthetic',
            run=self.run_done(), verify=self.verify_ok(seen))
        self.assertEqual((state, why), ('done', 'verified'))
        self.db.finish(key, state, why)
        entry = cli.dispatch(self.db, 'collect', {'run': rid})['jobs'][0]
        self.assertEqual(entry['state'], 'done')
        self.assertIn('patch', entry)
        self.assertEqual(entry['verify_exit'], 0)
        self.assertNotIn('handoff', entry)
        self.assertFalse((Path(entry['report']).parent / 'HANDOFF.md').exists())
        self.assertFalse(self.db.ledger.session(sid).get('handoff_ref'))

    def test_final_input_estimate_can_warn_before_reported_usage(self):
        self.cfg.update(handoff_at=3, stop_at=4, warn_tokens=1000, stop_tokens=2000)
        rid, key, sid = self.claimed()
        req, = self.delivered(key, sid, 1, input_tokens=100)
        self.db.ledger.mark_request(req['request_id'], meta={'estimated_input': 1000})
        state, why = engine.execute(self.db, key, self.cfg, 'synthetic',
                                    run=self.run_done(), verify=self.verify_ok([]))
        self.db.finish(key, state, why)
        entry = self.assert_completed_handoff(rid, sid)
        self.assertIn('DONE', Path(entry['handoff']).read_text())
        events = self.db.ledger.events(sid)
        self.assertEqual([e['outcome'] for e in events if e['kind'] == 'handoff'],
                         ['completed'])

    def test_unconfirmed_delivery_cannot_produce_a_completion_note(self):
        self.cfg.update(handoff_at=2, stop_at=3)
        for flags in ({'delivered': 0}, {'usage_verified': 0}, {'upstream_status': 503}):
            with self.subTest(flags=flags):
                rid, key, sid = self.claimed()
                first, _ = self.delivered(key, sid, 2)
                self.db.ledger.mark_request(first['request_id'], **flags)
                state, why = engine.execute(self.db, key, self.cfg, 'synthetic',
                                            run=self.run_done(), verify=self.verify_ok([]))
                self.db.finish(key, state, why)
                entry = cli.dispatch(self.db, 'collect', {'run': rid})['jobs'][0]
                self.assertNotIn('handoff', entry)
                self.assertFalse(self.db.ledger.session(sid)['handoff_ref'])

    def test_failed_verification_at_reminder_threshold_has_no_completed_handoff(self):
        self.cfg.update(handoff_at=1, stop_at=2, warn_tokens=1000, stop_tokens=2000)
        rid, key, sid = self.claimed()
        self.delivered(key, sid, 1, input_tokens=100)

        def verify(key, candidate, command, image):
            return 1

        state, why = engine.execute(
            self.db, key, self.cfg, 'synthetic',
            run=self.run_done(), verify=verify)
        self.assertEqual((state, why), ('failed', 'verification_failed'))
        self.db.finish(key, state, why)
        entry = cli.dispatch(self.db, 'collect', {'run': rid})['jobs'][0]
        self.assertEqual(entry['state'], 'failed')
        self.assertEqual(entry['verify_exit'], 1)
        self.assertNotIn('handoff', entry)
        self.assertNotIn('patch', entry)
        self.assertFalse((Path(entry['report']).parent / 'HANDOFF.md').exists())
        self.assertFalse(self.db.ledger.session(sid).get('handoff_ref'))

    def test_tampered_completed_handoff_is_rejected_by_collect(self):
        self.cfg.update(handoff_at=1, stop_at=2)
        rid, key, sid = self.claimed()
        self.delivered(key, sid, 1, input_tokens=100)
        seen = []
        state, why = engine.execute(
            self.db, key, self.cfg, 'synthetic',
            run=self.run_done(), verify=self.verify_ok(seen))
        self.assertEqual((state, why), ('done', 'verified'))
        self.db.finish(key, state, why)
        entry = self.assert_completed_handoff(rid, sid)
        note = Path(entry['handoff'])
        note.write_text(note.read_text() + '\nchanged\n')
        with self.assertRaisesRegex(ValueError, 'artifact_changed'):
            cli.dispatch(self.db, 'collect', {'run': rid})


if __name__ == '__main__':
    unittest.main()
