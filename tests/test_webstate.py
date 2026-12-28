"""T02 webstate tests: temporary synthetic SQLite fixtures and mocked systemctl only."""
import hashlib
import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from relay import account, webstate

SCHEMA = """
CREATE TABLE runs(id TEXT PRIMARY KEY,repo TEXT,paths TEXT,created INT);
CREATE TABLE jobs(run TEXT,name TEXT,spec TEXT,state TEXT,session INT DEFAULT 0,
  calls INT DEFAULT 0,tokens INT DEFAULT 0,tools INT DEFAULT 0,humans INT DEFAULT 0,
  reason TEXT DEFAULT '',question TEXT,answer TEXT,version INT DEFAULT 0,
  PRIMARY KEY(run,name));
CREATE TABLE sessions(run TEXT,name TEXT,n INT,calls INT,tokens INT,tools INT,
  humans INT,state TEXT,reason TEXT,PRIMARY KEY(run,name,n));
CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);
"""


def completed(state):
    return subprocess.CompletedProcess(['systemctl'], 0, stdout=state + '\n', stderr='')


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / 'jobs.db'
        db = sqlite3.connect(self.db)
        db.executescript(SCHEMA)
        db.commit()
        db.close()

    def sql(self, query, params=()):
        db = sqlite3.connect(self.db)
        try:
            db.execute(query, params)
            db.commit()
        finally:
            db.close()

    def add_run(self, rid, created=1_700_000_000_000_000_000, repo='/private/repo', paths='["/private/path"]'):
        self.sql('INSERT INTO runs VALUES(?,?,?,?)', (rid, repo, paths, created))

    def add_job(self, run, name, state='queued', session=0, calls=0, tools=0, tokens=0,
                humans=0, reason='', spec='SECRET SPEC', question='SECRET QUESTION',
                answer='SECRET ANSWER'):
        self.sql(
            'INSERT INTO jobs(run,name,spec,state,session,calls,tools,tokens,humans,reason,question,answer) '
            'VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
            (run, name, spec, state, session, calls, tools, tokens, humans, reason, question, answer),
        )

    def set_meta(self, key, value):
        self.sql('INSERT OR REPLACE INTO meta VALUES(?,?)', (key, json.dumps(value)))

    def snapshot(self, service='active'):
        with patch.object(webstate.subprocess, 'run', return_value=completed(service)):
            return webstate.snapshot(self.root)


class Shape(Fixture):
    def test_empty_database(self):
        out = self.snapshot()
        self.assertEqual(set(out), {'service', 'database', 'counts', 'account', 'forecast',
                                    'last_failure', 'runs'})
        self.assertEqual(out['service'], 'active')
        self.assertEqual(out['database'], 'ok')
        self.assertEqual(list(out['counts']), list(webstate.STATES))
        self.assertEqual(set(out['counts'].values()), {0})
        self.assertEqual(out['runs'], [])
        self.assertIsNone(out['account'])
        self.assertIsNone(out['forecast'])
        self.assertIsNone(out['last_failure'])

    def test_missing_database_is_unavailable(self):
        self.db.unlink()
        out = self.snapshot('inactive')
        self.assertEqual(out['database'], 'unavailable')
        self.assertEqual(out['service'], 'inactive')
        self.assertEqual(out['counts'], {state: 0 for state in webstate.STATES})
        self.assertEqual(out['runs'], [])
        self.assertFalse(self.db.exists())

    def test_counts_cover_every_state(self):
        rid = 'a' * 32
        self.add_run(rid)
        expected = {'queued': 2, 'running': 1, 'waiting': 1, 'done': 3,
                    'failed': 1, 'blocked': 2, 'cancelled': 1, 'stopped': 1, 'handoff_ready': 1, 'paused': 1}
        name = {'queued': ['A0', 'A1'], 'running': ['B0'], 'waiting': ['C0'],
                'done': ['D0', 'D1', 'D2'], 'failed': ['E0'], 'blocked': ['F0', 'F1'],
                'cancelled': ['G0'], 'stopped': ['H0'], 'handoff_ready': ['I0'], 'paused': ['J0']}
        for state, names in name.items():
            for job in names:
                self.add_job(rid, job, state)
        out = self.snapshot()
        self.assertEqual(out['counts'], expected)

    def test_corrupt_database_is_unavailable(self):
        self.db.write_bytes(b'not a sqlite file at all')
        out = self.snapshot()
        self.assertEqual(out['database'], 'unavailable')
        self.assertEqual(out['counts'], {state: 0 for state in webstate.STATES})

    def test_missing_tables_is_unavailable(self):
        self.db.unlink()
        sqlite3.connect(self.db).close()
        self.assertEqual(self.snapshot()['database'], 'unavailable')


class Runs(Fixture):
    def test_run_and_job_whitelist(self):
        rid = '0123456789abcdef0123456789abcdef'
        self.add_run(rid, 1_700_000_000_123_456_789)
        self.add_job(rid, 'A', 'done', session=2, calls=7, tools=3, tokens=123,
                     humans=1, reason='verified')
        out = self.snapshot()
        self.assertEqual(len(out['runs']), 1)
        run = out['runs'][0]
        self.assertEqual(set(run), {'id', 'created', 'jobs', 'integration'})
        self.assertEqual(run['id'], rid)
        self.assertEqual(run['created'], 1_700_000_000)
        self.assertEqual(set(run['jobs'][0]), {'name', 'state', 'session', 'calls', 'tools',
                                               'tokens', 'humans', 'reason'})
        self.assertEqual(run['jobs'][0], {'name': 'A', 'state': 'done', 'session': 2,
                                          'calls': 7, 'tools': 3, 'tokens': 123,
                                          'humans': 1, 'reason': 'verified'})
        encoded = json.dumps(out, ensure_ascii=False)
        for secret in ('SECRET SPEC', 'SECRET QUESTION', 'SECRET ANSWER',
                       '/private/repo', '/private/path'):
            self.assertNotIn(secret, encoded)
        self.assertIsNone(run['integration'])

    def test_last_thirty_newest_first(self):
        for i in range(35):
            rid = f'{i:032x}'
            self.add_run(rid, (1_700_000_000 + i) * 1_000_000_000)
        out = self.snapshot()
        self.assertEqual(len(out['runs']), 30)
        self.assertEqual(out['runs'][0]['id'], f'{34:032x}')
        self.assertEqual(out['runs'][-1]['id'], f'{5:032x}')
        self.assertEqual(len({run['id'] for run in out['runs']}), 30)

    def test_seconds_input_accepted(self):
        self.add_run('a' * 32, 1_700_000_000)
        self.assertEqual(self.snapshot()['runs'][0]['created'], 1_700_000_000)

    def test_integration_states_only(self):
        for i, state in enumerate(('verified', 'blocked', 'other')):
            rid = f'{i:032x}'
            self.add_run(rid, 1_700_000_000 + i)
            folder = self.root / rid
            folder.mkdir()
            (folder / 'integration.json').write_text(json.dumps(
                {'state': state, 'files': ['/private/result.patch'], 'checks': {'x': 1}}))
        self.add_run('f' * 32, 1_700_000_010)
        (self.root / ('f' * 32)).mkdir()
        (self.root / ('f' * 32) / 'integration.json').write_text('{bad json')
        out = self.snapshot()
        got = {run['id']: run['integration'] for run in out['runs']}
        self.assertEqual(got['0' * 31 + '0'], 'verified')
        self.assertEqual(got['0' * 31 + '1'], 'blocked')
        self.assertIsNone(got['0' * 31 + '2'])
        self.assertIsNone(got['f' * 32])
        self.assertNotIn('/private/result.patch', json.dumps(out))


class Meta(Fixture):
    def test_account_is_whitelisted(self):
        raw = {'ok': True, 'observed_at': '2026-12-26T11:00:00+08:00', 'pass_rate': '90%',
               'passed': 9, 'judged': 10, 'failed': 1, 'in_progress': 0, 'limit': 2,
               'max_limit': 32, 'next_review': 5, 'threshold_percent': 80.0,
               'secret': 'ACCOUNT_SECRET'}
        self.set_meta('account', raw)
        out = self.snapshot()
        self.assertEqual(out['account'], {'ok': True, **{k: raw[k] for k in account.SNAPSHOT_FIELDS}})
        self.assertNotIn('ACCOUNT_SECRET', json.dumps(out))
        self.assertTrue(out['account']['ok'])

    def test_account_error_envelope_is_safe(self):
        self.set_meta('account', {'ok': False, 'error': 'needs_interactive_login',
                                  'detail': '/private/token'})
        self.assertEqual(self.snapshot()['account'],
                         {'ok': False, 'error': 'needs_interactive_login'})
        self.set_meta('account', {'ok': False, 'error': '/private/path token'})
        self.assertEqual(self.snapshot()['account'], {'ok': False})

    def test_account_bad_payload_is_null(self):
        for value in ({}, 'nonsense', {'ok': True, 'observed_at': 'not a date'}):
            self.set_meta('account', value)
            self.assertIsNone(self.snapshot()['account'])

    def test_forecast_is_whitelisted(self):
        self.set_meta('forecast', {'due': True, 'boundary': 5, 'advisory': True,
                                    'band': '90_to_95', 'action': 'up', 'current_limit': 2,
                                    'suggested_limit': 4, 'max_limit': 32,
                                    'dedupe_key': 'eval:5', 'secret': 'FORECAST_SECRET'})
        out = self.snapshot()
        self.assertEqual(set(out['forecast']), set(webstate._FORECAST_FIELDS))
        self.assertTrue(out['forecast']['due'])
        self.assertEqual(out['forecast']['boundary'], 5)
        self.assertNotIn('FORECAST_SECRET', json.dumps(out))

    def test_forecast_missing_is_null(self):
        self.assertIsNone(self.snapshot()['forecast'])

    def test_last_failure_is_safe_summary(self):
        self.set_meta('last_failure', {'time': 1_700_000_000,
                                        'reason': 'scheduler_configuration_or_runtime',
                                        'detail': '/private/stack trace SECRET'})
        out = self.snapshot()
        self.assertEqual(out['last_failure'], {'time': 1_700_000_000,
                                                 'reason': 'scheduler_configuration_or_runtime'})
        self.assertNotIn('/private/stack trace SECRET', json.dumps(out))

    def test_last_failure_unsafe_text_dropped(self):
        self.set_meta('last_failure', {'time': 5, 'reason': 'bad reason /etc/passwd'})
        self.assertEqual(self.snapshot()['last_failure'], {'time': 5})
        self.set_meta('last_failure', 'just text')
        self.assertIsNone(self.snapshot()['last_failure'])

    def test_malformed_meta_json_is_null(self):
        self.sql("INSERT OR REPLACE INTO meta VALUES('account','{oops')")
        out = self.snapshot()
        self.assertEqual(out['database'], 'ok')
        self.assertIsNone(out['account'])


class ReadOnly(Fixture):
    def test_snapshot_does_not_change_database(self):
        self.add_run('a' * 32)
        self.add_job('a' * 32, 'A')
        before = self.db.read_bytes()
        digest = hashlib.sha256(before).hexdigest()
        self.snapshot()
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(), digest)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ['jobs.db'])

    def test_connection_uses_read_only_uri(self):
        real = sqlite3.connect
        calls = []

        def spy(database, *args, **kwargs):
            calls.append((database, kwargs))
            return real(database, *args, **kwargs)

        with patch.object(webstate.sqlite3, 'connect', side_effect=spy):
            with patch.object(webstate.subprocess, 'run', return_value=completed('active')):
                webstate.snapshot(self.root)
        self.assertEqual(calls[0][0], 'file:' + str(self.db) + '?mode=ro')
        self.assertTrue(calls[0][1].get('uri'))


class Service(Fixture):
    def test_service_command_and_state(self):
        with patch.object(webstate.subprocess, 'run', return_value=completed('inactive')) as mock:
            out = webstate.snapshot(self.root)
        self.assertEqual(out['service'], 'inactive')
        self.assertEqual(mock.call_args.args[0],
                         ['systemctl', 'is-active', 'codex-relay.service'])

    def test_unusual_service_output(self):
        for stdout, expected in (('failed\n', 'failed'), ('unknown\n', 'unknown'),
                                 ('nonsense\n', 'unknown'), ('', 'unknown')):
            result = subprocess.CompletedProcess(['systemctl'], 1, stdout=stdout, stderr='x')
            with patch.object(webstate.subprocess, 'run', return_value=result):
                self.assertEqual(webstate.snapshot(self.root)['service'], expected)

    def test_service_failure_is_unknown(self):
        for error in (OSError('no systemctl'), subprocess.TimeoutExpired('systemctl', 2)):
            with patch.object(webstate.subprocess, 'run', side_effect=error):
                self.assertEqual(webstate.snapshot(self.root)['service'], 'unknown')


if __name__ == '__main__':
    unittest.main()
