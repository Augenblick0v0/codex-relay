"""T01 acceptance: durable, redacted controller notices and their delivery.

Everything here uses temporary SQLite stores and synthetic text only.  No
network, daemon, browser or provider is touched.
"""
import json
import tempfile
import unittest
from pathlib import Path

from relay import cli, events, ledger, monitor, notices
from relay.store import Store


class NoticeCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'store'
        self.db = Store(self.root)
        self.led = self.db.ledger
        self.run, self.task = 'run1', 'A'
        with self.db.tx() as conn:
            conn.execute('INSERT OR IGNORE INTO runs(id,repo,paths,created) VALUES(?,?,?,?)',
                         (self.run, str(self.root), '[]', 1))
            conn.execute('INSERT INTO jobs(run,name,spec,state) VALUES(?,?,?,?)',
                         (self.run, self.task, json.dumps({'deps': []}), 'queued'))
        self.assertEqual(self.db.claim(), (self.run, self.task))
        self.session = self.led.current_session(self.run, self.task)['session_id']

    def error(self, code='http_503', stage='gateway', **fields):
        return self.led.record_error(self.session, stage=stage, code=code, **fields)

    def texts(self):
        return json.dumps(notices.list_notices(self.db, limit=200), ensure_ascii=False)


class NoticeLifecycle(NoticeCase):
    def test_receipts_do_not_cross_runs_or_accept_unbounded_ack(self):
        self.error(action='请勿保存 example-synthetic-marker')
        item = notices.list_notices(self.db)['notices'][0]
        self.assertNotIn('example-synthetic-marker', self.texts())
        self.assertFalse(cli.dispatch(self.db, 'notices_ack', {'run':'other','ids':[item['notice_id']]})['acked'])
        with self.assertRaises(ValueError):
            cli.dispatch(self.db, 'notices_ack', {'all':True})
        notices.notify(self.db, run=self.run, meta={'request':{'terminal':'example-synthetic-marker'},
                                                    'raw':'example-synthetic-marker'})
        with self.db.tx() as sql:
            for row in sql.execute('SELECT meta FROM relay_notices'):
                self.assertNotIn('example-synthetic-marker', row[0])

    def test_error_is_redacted_deduped_and_never_auto_acknowledged(self):
        secret = 'sk-synthetic-verysecret-12345'
        self.error(message='Authorization: Bearer ' + secret,
                   evidence='x-api-key: ' + secret, confidence='high', action='retry')
        page = notices.list_notices(self.db)
        self.assertEqual(page['count'], 1)
        row = page['notices'][0]
        self.assertEqual(row['kind'], 'fault')
        self.assertEqual(row['code'], 'http_503')
        self.assertEqual(row['count'], 1)
        self.assertIsNone(row['ack_at'])
        self.assertNotIn(secret, self.texts())
        # Reading twice does not acknowledge and does not create a duplicate.
        again = notices.list_notices(self.db)
        self.assertEqual(again['count'], 1)
        self.assertEqual(again['notices'][0]['notice_id'], row['notice_id'])
        self.assertEqual(notices.summary(self.db)['unacknowledged'], 1)
        # The same still-open failure merges count; severity does not escalate.
        self.error(message='Authorization: Bearer ' + secret)
        merged = notices.list_notices(self.db)['notices'][0]
        self.assertEqual(merged['notice_id'], row['notice_id'])
        self.assertEqual(merged['count'], 2)
        self.assertEqual(merged['severity'], 'warning')
        self.assertFalse(merged['escalated'])

    def test_ack_then_escalation_returns_to_unacknowledged(self):
        ident = notices.notify(self.db, kind='fault', category='transport',
                               run=self.run, task=self.task, stage='gateway',
                               code='http_503', summary='上游 503', severity='warning')
        self.assertEqual(notices.ack(self.db, ids=[ident])['acked'], 1)
        self.assertEqual(notices.summary(self.db)['unacknowledged'], 0)
        # Same severity repeated stays quiet.
        notices.notify(self.db, kind='fault', category='transport', run=self.run,
                       task=self.task, stage='gateway', code='http_503',
                       summary='上游 503', severity='warning')
        self.assertEqual(notices.summary(self.db)['unacknowledged'], 0)
        # Severity escalation clears the ack and flags escalated.
        notices.notify(self.db, kind='fault', category='transport', run=self.run,
                       task=self.task, stage='gateway', code='http_503',
                       summary='上游 503 持续', severity='critical')
        row = notices.list_notices(self.db)['notices'][0]
        self.assertEqual(row['severity'], 'critical')
        self.assertTrue(row['escalated'])
        self.assertIsNone(row['ack_at'])
        self.assertEqual(notices.summary(self.db)['unacknowledged'], 1)
        self.assertEqual(notices.ack(self.db, all=True)['acked'], 1)

    def test_success_recovers_fault_and_records_linked_recovery(self):
        self.error(code='http_503')
        first = notices.list_notices(self.db)['notices'][0]
        request = self.led.begin_request(self.session)
        done = self.led.finish_request(request, terminal='complete')
        self.assertEqual(done['terminal'], 'complete')
        items = notices.list_notices(self.db)['notices']
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]['state'], 'recovered')
        recovery = items[1]
        self.assertEqual(recovery['kind'], 'recovery')
        self.assertEqual(recovery['root_id'], first['notice_id'])
        self.assertEqual(recovery['severity'], 'info')
        # An acknowledged fault stays quiet after recovery; recovery is new.
        self.assertEqual(notices.summary(self.db)['unacknowledged'], 2)
        notices.ack(self.db, all=True)
        # A new episode after recovery gets a fresh notice id.
        self.error(code='http_503')
        fresh = [r for r in notices.list_notices(self.db)['notices']
                 if r['kind'] == 'fault']
        self.assertEqual(len(fresh), 2)
        self.assertNotEqual(fresh[0]['notice_id'], fresh[1]['notice_id'])

    def test_paused_notice_carries_retry_counts(self):
        self.db.finish((self.run, self.task), 'running', 'http_503',
                       interruption={'limit': 0})
        items = [r for r in notices.list_notices(self.db)['notices']
                 if r['kind'] == 'paused']
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['code'], 'http_503')
        self.assertEqual(items[0]['retry_limit'], 0)
        self.assertEqual(items[0]['retries'], 0)
        self.assertEqual(items[0]['severity'], 'critical')
        self.assertIn('已暂停', items[0]['summary'])

    def test_emit_is_transactional_and_reusable(self):
        n = notices.emit(self.db, kind='note', category='transport', run=self.run,
                         task=self.task, summary='可复用事务内事件')
        self.assertTrue(isinstance(n, str) and n.startswith('ntc_'))
        self.assertEqual(notices.list_notices(self.db)['count'], 1)
        # A caller can combine the notice with its own write atomically.
        try:
            with self.db.tx() as conn:
                notices.emit(conn, kind='note', category='transport', run=self.run,
                             task=self.task, summary='回滚样例')
                raise RuntimeError('rollback')
        except RuntimeError:
            pass
        self.assertEqual(notices.list_notices(self.db)['count'], 1)


class NoticeWiring(NoticeCase):
    def test_wait_event_returns_unread_notices_and_keeps_cursor_compatible(self):
        events.ensure(self.db)
        self.error(code='http_503')
        event = events.wait_event(self.db, self.run, seconds=0)
        self.assertEqual(event['reason'], 'snapshot')
        self.assertEqual(len(event['notices']), 1)
        self.assertEqual(event['notices'][0]['code'], 'http_503')
        cursor = event['cursor']
        again = events.wait_event(self.db, self.run, cursor=cursor, seconds=0)
        self.assertEqual(again['reason'], 'timeout')
        # Reading never acknowledges: the notice is still in the next snapshot.
        self.assertEqual(len(again['notices']), 1)
        self.assertEqual(notices.summary(self.db)['unacknowledged'], 1)

    def test_monitor_wakes_once_per_notice_and_remembers_across_resume(self):
        events.ensure(self.db)
        self.error(code='http_503')
        event = events.wait_event(self.db, self.run, seconds=0)
        out = monitor.monitor(lambda **kw: event, self.run, seconds=0.05)
        self.assertEqual(out['reason'], 'notice')
        self.assertEqual(len(out['notices']), 1)
        # Same event with its resume state must not re-announce the notice.
        self.assertIn('notices', out['resume'])
        repeat = monitor.monitor(lambda **kw: event, self.run,
                                 cursor=out['resume'], seconds=0.05)
        self.assertNotEqual(repeat['reason'], 'notice')
        # Acknowledge, then a different fault produces a new notice wake.
        notices.ack(self.db, all=True)
        self.error(code='timeout', stage='transport')
        later = events.wait_event(self.db, self.run, cursor=out['cursor'], seconds=0)
        woke = monitor.monitor(lambda **kw: later, self.run,
                               cursor=out['resume'], seconds=0.05)
        self.assertEqual(woke['reason'], 'notice')
        self.assertTrue(any(r['code'] == 'timeout' for r in woke['notices']))

    def test_monitor_wakes_on_escalation_after_ack(self):
        events.ensure(self.db)
        notices.notify(self.db, kind='fault', category='transport', run=self.run,
                       task=self.task, stage='gateway', code='http_503',
                       summary='上游 503', severity='warning')
        event = events.wait_event(self.db, self.run, seconds=0)
        out = monitor.monitor(lambda **kw: event, self.run, seconds=0.05)
        self.assertEqual(out['reason'], 'notice')
        notices.ack(self.db, all=True)
        notices.notify(self.db, kind='fault', category='transport', run=self.run,
                       task=self.task, stage='gateway', code='http_503',
                       summary='上游 503 持续', severity='critical')
        later = events.wait_event(self.db, self.run, cursor=out['cursor'], seconds=0)
        woke = monitor.monitor(lambda **kw: later, self.run,
                               cursor=out['resume'], seconds=0.05)
        self.assertEqual(woke['reason'], 'notice')
        self.assertTrue(woke['notices'][0]['escalated'])

    def test_cli_notices_and_ack_roundtrip(self):
        self.error(code='http_503')
        listed = cli.dispatch(self.db, 'notices', {'run': self.run})
        self.assertEqual(listed['count'], 1)
        notice_id = listed['notices'][0]['notice_id']
        out = cli.dispatch(self.db, 'notices_ack', {'ids': [notice_id]})
        self.assertEqual(out['acked'], 1)
        self.assertEqual(cli.dispatch(self.db, 'notices', {'run': self.run,
                                                            'acknowledged': False})['count'], 0)
        self.assertEqual(cli.dispatch(self.db, 'notices', {'run': self.run,
                                                            'acknowledged': True})['count'], 1)
        with self.assertRaises(ValueError):
            cli.dispatch(self.db, 'notices_ack', {})
        with self.assertRaises(ValueError):
            cli.dispatch(self.db, 'notices_ack', {'all': 'yes'})

    def test_status_backfills_unacknowledged_notices(self):
        self.error(code='http_503')
        snapshot = cli.status(self.db, self.run)
        self.assertEqual(snapshot['notice_summary']['unacknowledged'], 1)
        self.assertEqual(snapshot['notices'][0]['code'], 'http_503')
        notices.ack(self.db, all=True)
        self.assertEqual(cli.status(self.db, self.run)['notices'], [])

    def test_account_sync_box_is_bridged_once_and_recovers(self):
        self.db.meta('account_sync', {'state': 'failed', 'error_code': 'page_not_verified',
                                      'judgment_error': '', 'last_attempt': 1})
        first = notices.sync_account(self.db)
        self.assertEqual(len(first), 1)
        row = notices.list_notices(self.db)['notices'][0]
        self.assertEqual(row['kind'], 'sampling')
        self.assertEqual(row['category'], 'account')
        self.assertEqual(row['code'], 'page_not_verified')
        self.assertEqual(row['severity'], 'critical')
        self.assertTrue(row['needs_human'])
        # Same snapshot again is idempotent (no duplicate and no count inflate).
        self.assertEqual(notices.sync_account(self.db), [])
        self.assertEqual(notices.list_notices(self.db)['count'], 1)
        self.db.meta('account_sync', {'state': 'success', 'error_code': '',
                                      'judgment_error': '', 'last_attempt': 2})
        made = notices.sync_account(self.db)
        self.assertTrue(made)
        states = [(r['kind'], r['state']) for r in notices.list_notices(self.db)['notices']]
        self.assertIn(('sampling', 'recovered'), states)
        self.assertIn(('recovery', 'open'), states)
        # A judgment error is bridged as its own category.
        self.db.meta('account_sync', {'state': 'success', 'error_code': '',
                                      'judgment_error': 'judgment_unmatched',
                                      'last_attempt': 3})
        notices.sync_account(self.db)
        kinds = {r['kind'] for r in notices.list_notices(self.db)['notices']}
        self.assertIn('judgment', kinds)


if __name__ == '__main__':
    unittest.main()
