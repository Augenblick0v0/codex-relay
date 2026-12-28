"""Ledger tests: empty and old-version stores, lifecycle, cost dedupe, exports.

All fixtures are local, temporary SQLite databases.  No network or daemon is
started.
"""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from relay import ledger
from relay.store import Store

OLD_SCHEMA = """
CREATE TABLE runs(id TEXT PRIMARY KEY,repo TEXT,paths TEXT,created INT);
CREATE TABLE jobs(run TEXT,name TEXT,spec TEXT,state TEXT,session INT DEFAULT 0,
  calls INT DEFAULT 0,tokens INT DEFAULT 0,tools INT DEFAULT 0,humans INT DEFAULT 0,
  reason TEXT DEFAULT '',question TEXT,answer TEXT,version INT DEFAULT 0,
  PRIMARY KEY(run,name));
CREATE TABLE sessions(run TEXT,name TEXT,n INT,calls INT,tokens INT,tools INT,
  humans INT,state TEXT,reason TEXT,PRIMARY KEY(run,name,n));
CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);
"""


class LedgerCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'store'
        self.db = Store(self.root)
        self.led = self.db.ledger

    def seed_job(self, name='A', run='run1'):
        """Insert a minimal queued job without running the submission scanner."""
        with self.db.tx() as conn:
            conn.execute('INSERT OR IGNORE INTO runs(id,repo,paths,created) VALUES(?,?,?,?)',
                         (run, str(self.root), '[]', 1))
            conn.execute('INSERT INTO jobs(run,name,spec,state) VALUES(?,?,?,?)',
                         (run, name, json.dumps({'deps': []}), 'queued'))
        return (run, name)

    def claim(self, name='A', run='run1'):
        key = self.seed_job(name, run)
        self.assertEqual(self.db.claim(), key)
        session = self.led.current_session(run, name)
        self.assertIsNotNone(session)
        return session['session_id']


class MigrationTests(LedgerCase):
    def test_fresh_migration_is_repeatable(self):
        empty = self.led.counts()
        self.assertEqual(set(empty), {'sessions', 'requests', 'events', 'errors',
                                      'charges', 'judgments', 'snapshots', 'aliases'})
        self.assertEqual(sum(empty.values()), 0)
        with self.db.tx() as conn:
            out = ledger.migrate(conn)
        self.assertEqual(out['sessions_added'], 0)
        self.assertEqual(self.led.counts(), empty)
        with self.db.tx() as conn:
            ledger.migrate(conn)
        self.assertEqual(self.led.counts(), empty)
        self.db = Store(self.root)  # reopen: __init__ migrates again
        self.assertEqual(self.db.ledger.counts(), empty)

    def test_legacy_migration_keeps_rows_and_does_not_make_tokens_cumulative(self):
        root = Path(self.tmp.name) / 'legacy-store'
        root.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(root / 'jobs.db')
        conn.executescript(OLD_SCHEMA)
        conn.execute('INSERT INTO runs VALUES(?,?,?,?)', ('oldrun', '/repo', '[]', 1))
        spec = json.dumps({'deps': []})
        conn.execute("INSERT INTO jobs(run,name,spec,state,session,calls,tokens,tools,humans,"
                     "reason,question,answer,version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     ('oldrun', 'A', spec, 'done', 2, 3, 40, 4, 1, '', None, None, 5))
        conn.execute("INSERT INTO jobs(run,name,spec,state,session,calls,tokens,tools,humans,"
                     "reason,question,answer,version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     ('oldrun', 'B', spec, 'running', 1, 2, 77, 1, 0, '', None, None, 2))
        conn.execute("INSERT INTO jobs(run,name,spec,state,session,calls,tokens,tools,humans,"
                     "reason,question,answer,version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     ('oldrun', 'C', spec, 'queued', 0, 0, 0, 0, 0, '', None, None, 0))
        conn.execute('INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?,?)',
                     ('oldrun', 'A', 1, 2, 80, 1, 0, 'done', ''))
        conn.execute('INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?,?)',
                     ('oldrun', 'A', 2, 1, 40, 3, 1, 'done', ''))
        conn.commit()
        conn.close()

        db = Store(root)  # opening the old database runs the migration
        led = db.ledger
        self.assertEqual(led.counts()['sessions'], 3)
        a1 = led.session_for('oldrun', 'A', 1)
        a2 = led.session_for('oldrun', 'A', 2)
        b1 = led.session_for('oldrun', 'B', 1)
        self.assertEqual((a1['state'], a2['state'], b1['state']),
                         ('done', 'done', 'running'))
        self.assertEqual(a2['legacy_tokens'], 40)
        self.assertEqual(a1['legacy_tokens'], 80)
        self.assertEqual(b1['legacy_tokens'], 77)
        for row in (a1, a2, b1):
            self.assertEqual(row['legacy_tokens_kind'], 'latest_input')
        self.assertIsNone(led.session_for('oldrun', 'C', 1))  # never claimed

        # Legacy tokens are a snapshot of the last input, never cumulative usage.
        totals = led.usage_totals(session_id=a2['session_id'])
        self.assertEqual(totals['requests'], 0)
        self.assertEqual(totals['input_tokens'], 0)
        self.assertEqual(totals['total_tokens'], 0)
        self.assertEqual(totals['uncached_input_tokens'], 0)

        # Existing surfaces remain intact and old fields are still readable.
        shown = db.show('oldrun')
        self.assertEqual(len(shown['history']), 2)
        self.assertEqual(shown['history'][0]['tokens'], 80)
        self.assertEqual([x['state'] for x in shown['jobs']], ['done', 'running', 'queued'])

        old_counts = led.counts()
        with db.tx() as conn:
            out = ledger.migrate(conn)
        self.assertEqual(out['sessions_added'], 0)
        self.assertEqual(led.counts(), old_counts)
        self.assertEqual(led.counts()['events'],
                         sum(1 for e in led.events(limit=1000) if e['kind'] == 'legacy_import'))
        db = Store(root)
        self.assertEqual(db.ledger.counts(), old_counts)

        # A post-migration claim continues at the next ordinal with a fresh row.
        self.assertEqual(db.claim(), ('oldrun', 'C'))
        c1 = db.ledger.current_session('oldrun', 'C')
        self.assertEqual((c1['ordinal'], c1['state']), (1, 'running'))
        self.assertEqual(db.ledger.counts()['sessions'], 4)


class LifecycleTests(LedgerCase):
    def test_claim_wait_answer_handoff_and_finish(self):
        key = self.seed_job('A', 'run1')
        self.assertIsNone(self.led.current_session('run1', 'A'))
        self.assertEqual(self.db.claim(), key)

        s1 = self.led.current_session('run1', 'A')
        self.assertEqual((s1['ordinal'], s1['state']), (1, 'running'))
        self.assertEqual([e['kind'] for e in self.led.timeline(s1['session_id'])],
                         ['session_start'])

        self.assertTrue(self.db.change(key, state='waiting', question='which?'))
        self.assertEqual(self.led.session(s1['session_id'])['state'], 'waiting')
        kinds = [e['kind'] for e in self.led.timeline(s1['session_id'])]
        self.assertIn('state_change', kinds)

        qid = self.db.get(key)['version']
        self.db.answer(key, qid, 'use option A', lambda _: None)
        self.assertEqual(self.led.session(s1['session_id'])['state'], 'running')
        self.assertIn('relay_input',
                      [e['kind'] for e in self.led.timeline(s1['session_id'])])

        self.db.finish(key, 'queued', 'handoff')
        s1 = self.led.session(s1['session_id'])
        self.assertEqual((s1['state'], s1['handoff_reason']), ('queued', 'handoff'))
        self.assertIsNotNone(s1['ended_at'])
        kinds = [e['kind'] for e in self.led.timeline(s1['session_id'])]
        self.assertIn('session_end', kinds)
        self.assertIn('handoff', kinds)

        self.assertEqual(self.db.claim(), key)  # handoff: same job, new session
        s2 = self.led.current_session('run1', 'A')
        self.assertEqual(s2['ordinal'], 2)
        self.assertEqual(s2['predecessor_id'], s1['session_id'])
        self.assertEqual(s2['state'], 'running')
        self.assertEqual(s2['handoff_reason'], 'handoff')
        s1_events = self.led.timeline(s1['session_id'])
        self.assertEqual([e['seq'] for e in s1_events], list(range(1, len(s1_events) + 1)))

        self.db.finish(key, 'done', 'complete')
        s2 = self.led.session(s2['session_id'])
        self.assertEqual(s2['state'], 'done')
        self.assertIsNotNone(s2['ended_at'])

    def test_cancel_marks_session(self):
        key = self.seed_job('A', 'run1')
        self.assertEqual(self.db.claim(), key)
        self.db.change(key, state='waiting', question='stop?')
        self.assertEqual(self.db.cancel('run1'), 1)
        session = self.led.current_session('run1', 'A')
        self.assertEqual((session['state'], session['reason']), ('cancelled', 'cancelled'))
        self.assertIsNotNone(session['ended_at'])
        self.assertIn('cancelled', [e['kind'] for e in
                                    self.led.events(session_id=session['session_id'])])
        self.assertIsNone(self.db.claim())

    def test_restart_blocks_session_and_reopen_does_not_duplicate(self):
        key = self.seed_job('A', 'run1')
        self.assertEqual(self.db.claim(), key)
        self.db.change(key, state='waiting', question='continue?')
        self.assertEqual(self.db.recover(), [key])
        session = self.led.current_session('run1', 'A')
        self.assertEqual((session['state'], session['reason']),
                         ('blocked', 'restart_inspect_checkpoint'))
        self.assertIn('restart', [e['kind'] for e in
                                  self.led.events(session_id=session['session_id'])])
        before = self.led.counts()
        self.assertEqual(self.db.recover(), [])
        self.db = Store(self.root)
        self.assertEqual(self.db.ledger.counts(), before)
        self.assertEqual(self.db.ledger.session(session['session_id'])['state'], 'blocked')


class RequestAndCostTests(LedgerCase):
    def test_request_attempt_usage_and_stream_cut(self):
        sid = self.claim('A')
        req = self.led.begin_request(sid, turn_id='turn-1', source_id='attempt:1')
        self.assertEqual(req, self.led.begin_request(sid, turn_id='turn-1',
                                                     source_id='attempt:1'))
        row = self.led.request(req)
        self.assertEqual((row['terminal'], row['sent'], row['ordinal']), ('pending', 0, 1))

        self.led.mark_request(req, sent=1)
        self.assertEqual(self.led.request(req)['sent'], 1)
        self.led.finish_request(
            req, terminal='complete', upstream_status=200, response_id='resp-1',
            usage={'input_tokens': 100, 'total_tokens': 150,
                   'cached_input_tokens': 20, 'reasoning_tokens': 10,
                   'source': 'response:resp-1'})
        row = self.led.request(req)
        self.assertEqual((row['terminal'], row['delivered'], row['has_output']),
                         ('complete', 1, 1))
        self.assertEqual((row['output_tokens'], row['total_tokens'],
                          row['cached_input_tokens'], row['reasoning_tokens']),
                         (50, 150, 20, 10))
        self.assertEqual(row['usage_verified'], 1)
        self.assertEqual(row['usage_source'], 'response:resp-1')
        self.assertIsNotNone(row['duration_ms'])

        totals = self.led.usage_totals(session_id=sid)
        self.assertEqual((totals['requests'], totals['verified_requests']), (1, 1))
        self.assertEqual((totals['input_tokens'], totals['output_tokens'],
                          totals['total_tokens']), (100, 50, 150))
        self.assertEqual(totals['uncached_input_tokens'], 80)

        # Repeating the same final response does not create a second count.
        self.led.finish_request(
            req, terminal='complete', upstream_status=200, response_id='resp-1',
            usage={'input_tokens': 100, 'total_tokens': 150,
                   'cached_input_tokens': 20, 'reasoning_tokens': 10})
        self.assertEqual(self.led.usage_totals(session_id=sid)['input_tokens'], 100)
        self.assertEqual(self.led.usage_totals(session_id=sid)['requests'], 1)

        # Stream cut: attempt exists, sent, but no verified terminal usage.
        cut = self.led.begin_request(sid, source_id='attempt:2')
        self.led.mark_request(cut, sent=1)
        self.led.finish_request(cut, terminal='unknown')
        self.assertEqual(self.led.request(cut)['terminal'], 'unknown')
        self.assertEqual(self.led.request(cut)['usage_verified'], 0)
        totals = self.led.usage_totals(session_id=sid)
        self.assertEqual((totals['requests'], totals['verified_requests']), (2, 1))
        self.assertEqual(totals['input_tokens'], 100)

        self.assertEqual(self.led.requests(session_id=sid)[0]['request_id'], req)

    def test_charge_versions_dedupe_and_late_arrivals(self):
        sid = self.claim('A')
        req = self.led.begin_request(sid, source_id='attempt:1')
        first = self.led.record_charge('bill:1', version=2, amount_micros=100,
                                       request_id=req, confidence='platform_actual')
        again = self.led.record_charge('bill:1', version=2, amount_micros=100,
                                       request_id=req, confidence='platform_actual')
        self.assertEqual(first, again)
        self.assertEqual(self.led.net_charge(session_id=sid), 100)
        self.assertEqual(len(self.led.charges(session_id=sid)), 1)

        # A late, older version is kept for audit but never changes the total.
        self.led.record_charge('bill:1', version=1, amount_micros=50,
                               request_id=req)
        self.assertEqual(len(self.led.charge_history('bill:1')), 2)
        self.assertEqual(self.led.net_charge(session_id=sid), 100)

        self.led.record_charge('adjust:1', version=1, amount_micros=-20,
                               request_id=req, kind='adjustment')
        self.assertEqual(self.led.net_charge(session_id=sid), 80)

        # A newer version supersedes the prior decision as a whole.
        self.led.record_charge('bill:1', version=3, amount_micros=60,
                               request_id=req)
        self.assertEqual(self.led.net_charge(session_id=sid), 40)
        self.assertEqual(self.led.net_charge(request_id=req), 40)

        # Charge IDs are stable and resolvable like every other local ID.
        got = self.led.lookup(first)
        self.assertEqual((got['kind'], got['object_id']), ('charge', first))

    def test_judgment_versions_latest_and_withdrawn(self):
        sid = self.claim('A')
        j1 = self.led.record_judgment('grade:1', version=1, session_id=sid,
                                      result='passed', passed=True, reason='ok')
        j2 = self.led.record_judgment('grade:1', version=2, session_id=sid,
                                      result='failed', passed=False, reason='late')
        self.assertEqual(j1, self.led.record_judgment(
            'grade:1', version=1, session_id=sid, result='passed', passed=True))
        all_rows = self.led.judgments(session_id=sid)
        self.assertEqual([r['version'] for r in all_rows], [1, 2])
        latest = self.led.judgments(session_id=sid, latest=True)
        self.assertEqual(len(latest), 1)
        self.assertEqual((latest[0]['version'], latest[0]['result']), (2, 'failed'))
        self.led.record_judgment('grade:1', version=3, session_id=sid,
                                 result='withdrawn', state='withdrawn',
                                 reason='checked again')
        latest = self.led.judgments(session_id=sid, latest=True)
        self.assertEqual(latest[0]['state'], 'withdrawn')
        self.assertEqual(self.led.lookup(j1)['kind'], 'judgment')


class QueryAndRedactionTests(LedgerCase):
    def test_lookup_and_redacted_export(self):
        sid = self.claim('A')
        self.led.update_session(sid, thread_id='thread-abc',
                                platform_session_id='platform-1',
                                judgment_id='judgment-ext-1')
        req = self.led.begin_request(sid, source_id='attempt:1')
        self.led.finish_request(req, terminal='complete', upstream_status=200,
                                response_id='resp-abc',
                                usage={'input_tokens': 10, 'total_tokens': 12})
        eid = self.led.add_event(
            sid, 'note', summary='Authorization: Bearer top-secret-token sk-abcdefghijklmnop',
            source_id='note:secret')
        err = self.led.record_error(
            sid, req, stage='validation', code='400',
            message='bad Bearer top-secret-token',
            evidence='Authorization: Bearer top-secret-token',
            confidence='high', action='fix request', retryable=False,
            source_id='err:1')
        payload = {'api_key': 'sk-abcdefghijklmnop',
                   'nested': {'Authorization': 'Bearer top-secret-token'}, 'ok': 1}
        snap = self.led.record_snapshot('account', 'snap:1', payload,
                                        session_id=sid, source='fixture')
        self.assertEqual(snap, self.led.record_snapshot(
            'account', 'snap:1', payload, session_id=sid, source='fixture'))
        self.assertEqual(self.led.counts()['snapshots'], 1)

        got = self.led.lookup('resp-abc')
        self.assertEqual((got['kind'], got['object_id']), ('request', req))
        self.assertEqual(got['record']['request_id'], req)
        self.assertEqual(got['related']['session']['session_id'], sid)
        self.assertEqual(self.led.lookup('thread-abc')['object_id'], sid)
        self.assertEqual(self.led.lookup(err)['kind'], 'error')
        self.assertEqual(self.led.lookup(eid)['kind'], 'event')
        self.assertEqual(self.led.lookup(snap)['kind'], 'snapshot')
        self.assertEqual(self.led.lookup('attempt:1')['object_id'], req)
        self.assertEqual(self.led.lookup('note:secret')['object_id'], eid)
        self.assertEqual(self.led.lookup('err:1')['object_id'], err)
        self.assertEqual(self.led.lookup('snap:1')['object_id'], snap)
        self.assertIsNone(self.led.lookup('nothing-like-this'))

        exported = self.led.export(session_id=sid)
        blob = json.dumps(exported, ensure_ascii=False)
        self.assertEqual(exported['format'], 'relay-ledger-v1')
        self.assertEqual(len(exported['sessions']), 1)
        for secret in ('top-secret-token', 'sk-abcdefghijklmnop'):
            self.assertNotIn(secret, blob)
        self.assertIn('[REDACTED]', blob)
        saved = json.loads(exported['snapshots'][0]['payload'])
        self.assertEqual(saved['api_key'], '[REDACTED]')
        self.assertEqual(saved['nested']['Authorization'], '[REDACTED]')

        # Stored event rows are scrubbed at write time, not only on export.
        for event in self.led.events(session_id=sid):
            text = event['summary'] + event['outcome'] + event['meta']
            self.assertNotIn('top-secret-token', text)
        for error in self.led.errors(session_id=sid):
            text = error['message'] + error['evidence']
            self.assertNotIn('top-secret-token', text)

        all_export = self.led.export()
        self.assertEqual(len(all_export['requests']), 1)
        self.assertEqual(len(all_export['events']), self.led.counts()['events'])

    def test_event_dedupe_and_history_pages(self):
        sid = self.claim('A')
        before = len(self.led.timeline(sid))
        e1 = self.led.add_event(sid, 'note', summary='same event', source_id='note:dup')
        e2 = self.led.add_event(sid, 'note', summary='same event', source_id='note:dup')
        self.assertEqual(e1, e2)
        self.assertEqual(len(self.led.timeline(sid)), before + 1)
        with self.assertRaises(ValueError):
            self.led.add_event(sid, 'not-a-kind', summary='x')

        for i in range(5):
            self.led.add_event(sid, 'note', summary='event %d' % i,
                               source_id='note:%d' % i)
        seen, cursor, calls = [], 0, 0
        while True:
            page = self.led.page('events', after=cursor, limit=2, session_id=sid)
            calls += 1
            seen.extend(row['event_id'] for row in page['items'])
            cursor = page['next_cursor']
            if cursor is None:
                break
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(len(seen), before + 6)
        self.assertGreaterEqual(calls, 3)

        # Pages over the other ledger tables work with the same cursor contract.
        self.led.begin_request(sid, source_id='attempt:1')
        page = self.led.page('requests', limit=1)
        self.assertEqual(len(page['items']), 1)
        self.assertEqual(page['items'][0]['session_id'], sid)
        self.assertIsNone(page['next_cursor'])
        self.assertEqual(len(self.led.page('sessions', limit=1)['items']), 1)
        with self.assertRaises(ValueError):
            self.led.page('bogus')


if __name__ == '__main__':
    unittest.main()
