"""Offline regression tests using the same SQLite transactions as Store."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import json
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from relay import coordination, events
from relay.store import Store


class Clock:
    """Run an optional independent commit after the first poll."""

    def __init__(self, after_sleep=None):
        self.now = 0.0
        self.sleeps = []
        self.after_sleep = after_sleep

    def monotonic(self):
        return self.now

    def sleep(self, delay):
        if not 0 < delay <= 0.5:
            raise AssertionError(delay)
        self.sleeps.append(delay)
        self.now += delay
        if self.after_sleep:
            action, self.after_sleep = self.after_sleep, None
            action()


@contextmanager
def trace_reads():
    """Record SQL, including actual column reads, on new connections."""
    statements, columns, connections = [], set(), []
    connect = sqlite3.connect

    def observe(action, table, column, schema, trigger):
        if action == sqlite3.SQLITE_READ:
            columns.add((table, column))
        return sqlite3.SQLITE_OK

    def traced(*args, **kwargs):
        sql = connect(*args, **kwargs)
        connections.append(sql)
        sql.set_trace_callback(statements.append)
        sql.set_authorizer(observe)
        return sql

    with patch.object(sqlite3, 'connect', traced):
        yield statements, columns, connections


class StoreCase(unittest.TestCase):
    key = ('example', 'build')

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir='.')
        self.addCleanup(tmp.cleanup)
        self.db = Store(tmp.name)
        self.add_job(*self.key)

    def add_job(self, run, task):
        with self.db.tx() as sql:
            sql.execute("INSERT OR IGNORE INTO runs VALUES(?, '', '[]', 1)", (run,))
            sql.execute("INSERT INTO jobs(run,name,spec,state) VALUES(?,?,?,'queued')",
                        (run, task, json.dumps({'deps': []})))

    def poll(self, cursor=None, seconds=0):
        return events.wait_event(self.db, self.key[0], cursor, seconds)

    def review(self, stage='review'):
        return coordination.open_review(self.db, self.key, stage,
                                        {'summary': 'fixture detail'}, question='fixture prompt')


class EventTests(StoreCase):
    def test_initial_snapshot_reconnect_and_invalid_run(self):
        event = self.poll()
        cursor = event.pop('cursor')
        self.assertIsInstance(cursor, str)
        self.assertEqual(event, dict(
            run='example', reason='snapshot', integration={}, reviews=[], interruptions=[],
            jobs=[dict(name='build', state='queued', reason='', session=0)]))
        self.db = Store(self.db.root)
        self.assertEqual(self.poll(cursor)['reason'], 'timeout')
        self.assertEqual(self.db.claim(), self.key)
        changed = self.poll(cursor)
        self.assertEqual(changed['reason'], 'change')
        self.assertEqual(changed['jobs'][0]['session'], 1)
        for invalid in ('absent', '../example', '', None):
            with self.assertRaisesRegex(ValueError, 'unknown_run'):
                events.wait_event(self.db, invalid)

    def test_noise_waiting_replacement_answer_and_completion(self):
        self.db.claim()
        cursor = self.poll()['cursor']
        self.db.reserve(self.key, 1, 10)
        self.db.change(self.key, tools=3, tokens=12, humans=1)
        clock = Clock()
        with patch.object(events, 'time', clock):
            quiet = self.poll(cursor, 0.53)
        self.assertEqual(quiet['reason'], 'timeout')
        self.assertEqual(quiet['cursor'], cursor)
        self.assertAlmostEqual(clock.now, 0.53)
        self.assertLessEqual(len(clock.sleeps), 4)
        clock = Clock(lambda: self.db.change(self.key, state='waiting', question='first'))
        with patch.object(events, 'time', clock):
            waiting = self.poll(cursor, 30)
        self.assertEqual(waiting['reason'], 'change')
        self.assertEqual(waiting['jobs'], [dict(name='build', state='waiting', session=1,
                                                version=4, reason='')])
        self.assertEqual(len(clock.sleeps), 1)
        self.db.change(self.key, question='second')
        updated = self.poll(waiting['cursor'])
        self.assertEqual(updated['reason'], 'change')
        self.assertEqual(updated['jobs'][0]['version'], 5)
        self.db.answer(self.key, 5, 'continue', lambda _: None)
        resumed = self.poll(updated['cursor'])
        self.assertEqual(resumed['reason'], 'change')
        self.assertNotIn('version', resumed['jobs'][0])
        self.db.finish(self.key, 'done', 'complete')
        done = self.poll(resumed['cursor'])
        self.assertEqual(done['reason'], 'change')
        self.assertEqual(done['jobs'][0]['state'], 'done')

    def test_rollback_and_round_trip_between_polls(self):
        self.db.claim()
        event = self.poll()
        with self.assertRaisesRegex(RuntimeError, 'rollback'):
            with self.db.tx() as sql:
                sql.execute("UPDATE jobs SET state='waiting'")
                raise RuntimeError('rollback')
        self.assertEqual(self.poll(event['cursor'])['reason'], 'timeout')
        self.db.change(self.key, state='waiting')
        self.db.change(self.key, state='running')
        current = self.poll(event['cursor'])
        self.assertEqual(event['jobs'], current['jobs'])
        self.assertEqual(current['reason'], 'change')

    def test_bad_foreign_and_stale_cursors(self):
        cursor = self.poll()['cursor']
        self.add_job('other', 'build')
        foreign = events.wait_event(self.db, 'other')['cursor']
        self.assertEqual(self.poll(cursor)['reason'], 'timeout')
        for bad in (foreign, '', 'old', 0, {}, 'a' * 10000, cursor[:-1], cursor + '0'):
            with self.subTest(kind=type(bad)), patch.object(events, 'time', Clock()) as clock:
                event = self.poll(bad, 30)
                self.assertEqual(event['reason'], 'resync')
                self.assertEqual(event['cursor'], cursor)
                self.assertFalse(clock.sleeps)
        with self.db.tx() as sql:
            sql.executemany("UPDATE jobs SET session=? WHERE run='example'",
                            ((i,) for i in range(1, events._WINDOW + 2)))
            self.assertEqual(sql.execute('SELECT count(*) FROM relay_event_revisions').fetchone()[0], 2)
        self.assertEqual(self.poll(cursor)['reason'], 'resync')

    def test_upgrade_existing_reviews_and_repair_missing_trigger(self):
        self.db.claim()
        stage = self.review()
        first = self.poll()
        self.assertEqual(first['reviews'][0]['stage_id'], stage['stage_id'])
        with self.db.tx() as sql:
            sql.execute('DROP TRIGGER relay_event_coord_stages_update')
            sql.execute('UPDATE coord_stages SET version=version+1')
        repaired = self.poll(first['cursor'])
        self.assertEqual(repaired['reason'], 'resync')
        self.assertEqual(repaired['reviews'][0]['version'], 1)
        with self.db.tx() as sql:
            sql.execute('UPDATE coord_stages SET version=version+1')
        self.assertEqual(self.poll(repaired['cursor'])['reason'], 'change')

    def test_dispatch_flood_and_full_review_lifecycle(self):
        self.db.claim()
        first = self.poll()
        stage = self.review()
        stage_id = stage['stage_id']
        pending = self.poll(first['cursor'])
        self.assertEqual(pending['reason'], 'change')
        with self.db.tx() as sql:
            sql.executemany("""INSERT INTO coord_stages(stage_id,run,task,session_id,stage,created_at)
                               VALUES(?, 'example', 'build', 's', 'dispatch', ?)""",
                            ((str(i), stage['created_at'] + i) for i in range(80)))
            sql.execute("UPDATE coord_stages SET version=version+1 WHERE stage='dispatch'")
        event = self.poll(pending['cursor'])
        self.assertEqual(event['reason'], 'timeout')
        self.assertEqual(event['reviews'], [dict(task='build', stage_id=stage_id, stage='review',
                                                status='pending', version=0, session=1)])
        self.assertNotIn('truncated', event)
        claimed = coordination.claim_stage(self.db, run='example')
        actions = (
            ('claimed', lambda: None),
            ('answered', lambda: coordination.answer_stage(self.db, stage_id, claimed['version'],
                                                           'continue')),
            ('sent', lambda: coordination.mark_sent(self.db, stage_id)),
            (None, lambda: coordination.mark_delivered(self.db, stage_id)),
            ('pending', lambda: self.review('correction')),
        )
        for status, action in actions:
            action()
            event = self.poll(event['cursor'])
            self.assertEqual(event['reason'], 'timeout' if status in ('sent', None) else 'change')
            expected = [status] if status in ('pending', 'claimed') else []
            self.assertEqual([row['status'] for row in event['reviews']], expected)
        self.assertEqual(event['reviews'][0]['stage'], 'correction')

    def test_pause_and_claim_are_acknowledged_while_peer_runs(self):
        self.add_job('example', 'peer')
        self.db.claim()
        peer = self.db.claim()
        cursor = self.poll()['cursor']
        self.db.finish(peer, 'failed', 'timeout', interruption={'limit': 0})
        paused = self.poll(cursor)
        self.assertEqual(paused['reason'], 'change')
        self.assertEqual(paused['interruptions'], [dict(
            name='peer', state='paused', reason='timeout', retries=0, limit=0, next_at=None)])
        self.assertEqual(paused['jobs'][1]['version'], 2)
        self.review()
        coordination.claim_stage(self.db, run='example')
        claimed = self.poll(paused['cursor'])
        self.assertEqual(claimed['reason'], 'change')
        clock = Clock(lambda: self.db.reserve(self.key, 1, 10))
        with patch.object(events, 'time', clock):
            event = self.poll(claimed['cursor'], 1)
        self.assertEqual(event['reason'], 'timeout')
        self.assertEqual(clock.now, 1)

    def test_retry_schedule_change_and_removal(self):
        self.db.claim()
        cursor = self.poll()['cursor']
        self.db.finish(self.key, 'failed', 'client_closed', interruption={'limit': 2})
        retry = self.poll(cursor)
        self.assertEqual(retry['reason'], 'change')
        self.assertEqual(retry['interruptions'][0]['state'], 'retrying')
        with self.db.tx() as sql:
            sql.execute('UPDATE task_interruptions SET next_at=0')
        due = self.poll(retry['cursor'])
        self.assertEqual(due['reason'], 'change')
        self.assertEqual(due['interruptions'][0]['next_at'], 0)
        self.db.claim()
        active = self.poll(due['cursor'])
        self.assertEqual(active['interruptions'], [])
        with self.db.tx() as sql:
            sql.execute('DELETE FROM task_interruptions')
        self.assertEqual(self.poll(active['cursor'])['reason'], 'timeout')

    def test_integration_create_replace_and_delete(self):
        folder = self.db.root / 'example'
        folder.mkdir()
        path = folder / 'integration.json'
        cursor = self.poll()['cursor']
        data = json.dumps(dict(state='ready', detail='fixture detail'))
        clock = Clock(lambda: path.write_text(data))
        with patch.object(events, 'time', clock):
            ready = self.poll(cursor, 30)
        self.assertEqual(ready['reason'], 'change')
        self.assertEqual(ready['integration'], {'state': 'ready'})
        self.assertEqual(len(clock.sleeps), 1)
        self.assertEqual(self.poll(ready['cursor'])['reason'], 'timeout')
        replacement = folder / 'replacement'
        replacement.write_text(data)
        replacement.replace(path)
        new = self.poll(ready['cursor'])
        self.assertEqual(new['reason'], 'change')
        path.unlink()
        gone = self.poll(new['cursor'])
        self.assertEqual(gone['reason'], 'change')
        self.assertEqual(gone['integration'], {})

    def test_integration_ignores_links_malformed_and_unbounded_data(self):
        folder = self.db.root / 'example'
        folder.mkdir()
        path = folder / 'integration.json'
        other = self.db.root / 'other'
        other.mkdir()
        good = other / 'integration.json'
        good.write_text('{"state":"ready"}')
        path.symlink_to(good.resolve())
        self.assertEqual(self.poll()['integration'], {})
        path.unlink()
        for raw in ('{', '[]', '{"state":{}}', '{"state":"free form detail"}', 'x' * 70000):
            path.write_text(raw)
            self.assertEqual(self.poll()['integration'], {})
        self.assertTrue(self.poll()['truncated'])
        path.unlink()
        folder.rmdir()
        folder.symlink_to(other.resolve())
        self.assertEqual(self.poll()['integration'], {})

    def test_truncation_does_not_mask_hidden_review_revision(self):
        events.ensure(self.db)
        with self.db.tx() as sql:
            sql.executemany("""INSERT INTO coord_stages(stage_id,run,task,session_id,stage,created_at)
                               VALUES(?,'example','build','s','review',?)""",
                            ((str(i), i) for i in range(events._LIMIT + 1)))
        before = self.poll()
        self.assertTrue(before['truncated'])
        self.assertEqual(len(before['reviews']), events._LIMIT)
        with self.db.tx() as sql:
            sql.execute("UPDATE coord_stages SET version=version+1 WHERE stage_id='0'")
        after = self.poll(before['cursor'])
        self.assertEqual(after['reason'], 'change')
        self.assertEqual(before['reviews'], after['reviews'])
        with self.db.tx() as sql:
            sql.execute("DELETE FROM coord_stages WHERE stage_id='0'")
        final = self.poll(after['cursor'])
        self.assertEqual(final['reason'], 'change')
        self.assertNotIn('truncated', final)

    def test_quiet_poll_does_not_read_details_or_rebuild_schema(self):
        self.db.claim()
        self.review()
        with self.db.tx() as sql:
            sql.execute("UPDATE jobs SET reason='fixture detail'")
        cursor = self.poll()['cursor']
        with trace_reads() as (statements, columns, connections), patch.object(events, 'time', Clock()):
            event = self.poll(cursor, 1)
        self.assertEqual(len(connections), 1)
        self.assertEqual(event['reason'], 'timeout')
        self.assertTrue(event['truncated'])
        self.assertEqual(event['jobs'][0]['reason'], '')
        self.assertNotIn('fixture', json.dumps(event))
        self.assertFalse(any('CREATE ' in s or 'BEGIN IMMEDIATE' in s for s in statements))
        self.assertFalse({col for table, col in columns if table == 'jobs'} &
                         {'question', 'answer', 'spec', 'tokens', 'calls', 'tools', 'humans'})
        self.assertFalse({col for table, col in columns if table == 'coord_stages'} &
                         {'question', 'answer', 'evidence_json', 'evidence_version'})
        self.assertEqual(sum('FROM coord_stages' in s for s in statements), 1)

    def test_concurrent_initialization_and_uncommitted_writer(self):
        start = threading.Barrier(6)

        def initial(_):
            start.wait(timeout=5)
            return self.poll()['cursor']

        with ThreadPoolExecutor(max_workers=6) as pool:
            cursors = list(pool.map(initial, range(6)))
        self.assertEqual(len(set(cursors)), 1)
        with self.db.tx() as sql:
            sql.execute("UPDATE jobs SET state='running'")
            self.assertEqual(self.poll(cursors[0])['reason'], 'timeout')
        self.assertEqual(self.poll(cursors[0])['reason'], 'change')

    def test_cursor_and_rows_share_one_snapshot_during_concurrent_commit(self):
        with closing(sqlite3.connect(self.db.path)) as sql:
            self.assertEqual(sql.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
        events.ensure(self.db)
        summarize = events._summaries

        def between_reads(*args):
            # Another connection commits after the revision SELECT, before
            # the first summary SELECT. A torn read would show 'running'.
            self.assertEqual(pool.submit(self.db.claim).result(timeout=5), self.key)
            return summarize(*args)

        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(events, '_summaries', between_reads):
            first = self.poll()
        self.assertEqual(first['jobs'][0]['state'], 'queued')
        second = self.poll(first['cursor'])
        self.assertEqual(second['reason'], 'change')
        self.assertEqual(second['jobs'][0]['state'], 'running')


class CoordinationTests(StoreCase):
    def test_empty_startup_idempotent_reads_then_stage_details(self):
        self.assertIsNone(coordination.get_stage(self.db, 'none'))
        with trace_reads() as (statements, _, _):
            self.assertEqual(coordination.list_stages(self.db), [])
            self.assertEqual(coordination.wait_for_answer(self.db, 'none', 1),
                             {'status': 'missing', 'text': ''})
            coordination.ensure(self.db)
        self.assertFalse(any('CREATE ' in s or 'BEGIN IMMEDIATE' in s for s in statements))
        self.db.claim()
        row = self.review()
        self.assertEqual(coordination.get_stage(self.db, row['stage_id']), row)
        self.assertEqual(row['evidence'], {'summary': 'fixture detail'})
        self.assertEqual(coordination.list_stages(
            self.db, run='example', task='build', session_id=row['session_id'],
            status='open', stage='review', limit=1), [row])
        self.assertEqual(coordination.list_stages(self.db, run='other'), [])

    def test_wait_for_answer_sees_last_poll_commit_and_expiry(self):
        self.db.claim()
        stage_id = self.review()['stage_id']

        def update(status):
            with self.db.tx() as sql:
                sql.execute("UPDATE coord_stages SET status=?,answer='continue'", (status,))

        for status, expected in (
                ('answered', {'status': 'answered', 'text': 'continue'}),
                ('expired', {'status': 'closed', 'text': '', 'reason': 'expired'})):
            update('pending')
            clock = Clock(lambda: update(status))
            with patch.object(coordination, 'time', clock):
                result = coordination.wait_for_answer(self.db, stage_id, 0.02, poll=1)
            self.assertEqual(result, expected)
            self.assertEqual(clock.sleeps, [0.02])


    def test_timeout_loses_to_committed_answer_and_blocks_late_answer(self):
        self.db.claim()
        first = self.review()
        coordination.answer_stage(self.db, first['stage_id'], first['version'], 'continue')
        self.assertEqual(coordination.expire_unanswered(self.db, first['stage_id'])['status'], 'answered')
        second = self.review('correction')
        coordination.claim_stage(self.db, second['stage_id'])
        expired = coordination.expire_unanswered(self.db, second['stage_id'])
        self.assertEqual(expired['status'], 'expired')
        with self.assertRaises(ValueError):
            coordination.answer_stage(self.db, second['stage_id'], expired['version'], 'go')

    def test_cancel_check_is_read_only(self):
        self.db.claim()
        stage = self.review()
        self.db.cancel('example')
        with trace_reads() as (log, _, _):
            result = coordination.wait_for_answer(self.db, stage['stage_id'], 1, job=self.key)
        self.assertEqual(result['status'], 'aborted')
        self.assertFalse(any('BEGIN IMMEDIATE' in s for s in log))

    def test_wait_for_answer_timeout_abort_and_later_answer(self):
        self.db.claim()
        stage_id = self.review()['stage_id']
        with trace_reads() as (statements, columns, connections), patch.object(
                coordination, 'time', Clock()) as clock:
            response = coordination.wait_for_answer(self.db, stage_id, 0.13)
        self.assertEqual(response, {'status': 'timeout', 'text': ''})
        self.assertAlmostEqual(clock.now, 0.13)
        self.assertEqual(len(connections), 1)
        self.assertFalse(any('CREATE ' in s or 'BEGIN IMMEDIATE' in s for s in statements))
        self.assertEqual({col for table, col in columns if table == 'coord_stages'},
                         {'stage_id', 'answer', 'status'})
        self.assertEqual(coordination.wait_for_answer(self.db, stage_id, 30, abort=lambda: True),
                         {'status': 'aborted', 'text': ''})
        coordination.answer_stage(self.db, stage_id, 0, 'continue')
        self.assertEqual(coordination.wait_for_answer(self.db, stage_id, 0),
                         {'status': 'answered', 'text': 'continue'})


if __name__ == '__main__':
    unittest.main()
