"""Synthetic scheduler failures. No upstream traffic, Docker or external account."""
import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from relay import cli, coordination, dashboard, engine, recovery, web
from relay.store import Store
from tests.test_core import Fixture, task


class Interruptions(Fixture):
    def setUp(self):
        super().setUp()
        self.cfg['interruption_retries'] = 2
        self.run_id = self.submit(task(), task('B', 'b.py', ['A']))
        self.key = self.db.claim()
        coordination.ensure(self.db)

    def execute(self, result='timeout', change=None, check=None):
        observed = []
        def run(db, key, cfg, secret, work, gate, prompt, **kw):
            observed.append((prompt, (work / 'a.py').read_text()))
            if change is not None:
                (work / 'a.py').write_text(change)
            if check:
                check(work)
            if isinstance(result, Exception):
                raise result
            if result.startswith('HANDOFF'):
                return 'handoff', result
            if result.startswith('DONE'):
                return 'done', result
            return 'blocked', result

        with patch.object(engine.container, 'run', run), patch.object(engine.container, 'verify', return_value=0):
            engine.job(self.db, self.key, self.cfg, 'test')
        self.assertTrue(observed)
        return observed[0]

    def notice(self):
        return self.db.show(self.run_id)['interruptions'][0]

    def advance(self):
        due = self.notice()['next_at']
        with patch('relay.store.time.time',return_value=due):
            self.assertEqual(self.db.claim(), self.key)

    def test_unlimited_handoffs_and_successor_links(self):
        self.cfg['max_sessions'] = 3  # legacy configuration must have no effect
        for n in range(1, 6):
            prompt, before = self.execute('HANDOFF follow up', f'x = {n+1}\n')
            self.assertEqual(before, f'x = {n}\n')
            self.assertEqual('Read HANDOFF.md first' in prompt, n > 1)
            self.assertEqual(self.db.claim(), self.key)
        self.execute('DONE verified', 'x = 7\n')
        self.assertEqual(self.db.get(self.key)['state'], 'done')
        self.assertEqual(self.db.claim(), (self.run_id, 'B'))
        self.assertEqual(len(self.db.ledger.sessions(run=self.run_id, task='A')), 6)

    def test_backoff_survives_restart_exhaustion_notifies_and_resume_is_atomic(self):
        self.execute('transport_body_failed', 'x = 2\n')
        self.assertEqual(self.notice()['retries'], 1)
        self.assertIsNone(self.db.claim())
        self.db = Store(self.db.root)
        self.advance()
        prompt, work = self.execute(BrokenPipeError('private detail'), 'x = 3\n')
        self.assertEqual(work, 'x = 2\n')
        self.assertIn('Read HANDOFF.md', prompt)
        self.assertEqual(self.notice()['retries'], 2)
        self.advance()
        self.execute('client_closed', 'x = 4\n')
        self.assertEqual(self.db.get(self.key)['state'], 'paused')
        self.assertIsNone(self.db.claim())
        self.assertEqual(self.db.get((self.run_id, 'B'))['state'], 'queued')
        with patch.object(cli.time, 'sleep', side_effect=AssertionError('should return immediately')):
            controller = cli.dispatch(self.db,'wait',dict(run=self.run_id))
        item = controller['interruptions'][0]
        self.assertEqual(item['state'], 'paused')
        self.assertEqual(item['reason'], 'client_closed')
        self.assertEqual((item['retries'],item['limit']), (2,2))
        self.assertIsNone(item['next_at'])
        self.assertNotIn('private detail', json.dumps(controller))
        self.assertEqual(dashboard.todos(self.db.root,self.root)['interruptions'], [item])
        data = dict(run=self.run_id, name='A', version=item['version'])
        def click(_):
            try:
                return recovery.resume(self.db, **data)['ok']
            except ValueError:
                return False
        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(list(pool.map(click, range(2))), [True,False])
        self.assertEqual(self.db.claim(), self.key)
        _, before = self.execute('DONE tested', 'x = 5\n')
        self.assertEqual(before, 'x = 4\n')
        self.assertEqual(self.db.get(self.key)['state'], 'done')
        self.assertEqual(self.db.claim(), (self.run_id, 'B'))

    def test_zero_pauses_and_admin_action_requeues_with_new_budget(self):
        self.cfg['interruption_retries'] = 0
        self.execute()
        self.assertEqual(self.notice()['state'], 'paused')
        self.assertEqual(self.notice()['retries'], 0)
        args = dict(op='dash_retry_task',run=self.run_id,name='A',version=self.notice()['version'])
        with patch.object(web, 'ROOT', self.db.root):
            self.assertTrue(web.operation(args)['ok'])
            with self.assertRaises(ValueError):
                web.operation(args)
        self.assertEqual(self.db.claim(), self.key)
        self.cfg['interruption_retries'] = 1
        self.execute()
        self.assertEqual(self.notice()['retries'], 1)
        self.assertEqual(self.notice()['state'], 'retrying')

    def test_normal_progress_resets_budget_but_unchanged_handoff_stops(self):
        self.cfg['interruption_retries'] = 1
        self.execute()
        self.advance()
        self.execute('HANDOFF progress', 'x = 2\n')
        self.assertEqual(self.db.claim(), self.key)
        self.execute()
        self.assertEqual(self.notice()['state'],'paused')
        self.assertIsNone(self.notice()['next_at'])
        self.assertIsNone(Store(self.db.root).claim())
        self.assertTrue(recovery.resume(self.db,*self.key,self.db.get(self.key)['version'])['ok'])
        self.assertEqual(self.db.claim(),self.key)
        self.execute('HANDOFF no change')
        self.assertEqual(self.db.get(self.key)['reason'], 'handoff_no_progress')

    def test_restart_preserves_scoped_edits_and_does_not_repeat_recovery(self):
        def crash(db, key, cfg, secret, work, gate, prompt):
            (work/'a.py').write_text('x = 42\n')
            raise SystemExit
        with self.assertRaises(SystemExit):
            engine.execute(self.db,self.key,self.cfg,'test',run=crash)
        self.db=Store(self.db.root)
        with patch.object(engine.container,'stop'):
            engine.recover_workers(self.db,self.cfg)
            engine.recover_workers(self.db,self.cfg)
        self.assertEqual(self.notice()['retries'], 1)
        self.advance()
        self.assertEqual(self.execute('DONE verified')[1], 'x = 42\n')
        self.assertEqual(self.db.get(self.key)['state'], 'done')

    def test_restart_before_launch_and_cancel(self):
        with patch.object(engine.container,'stop'):
            engine.recover_workers(self.db,self.cfg)
        self.assertEqual(self.notice()['reason'], 'restart_inspect_checkpoint')
        self.db.cancel(self.run_id)
        self.assertIsNone(self.db.claim())
        self.assertNotIn('interruptions', self.db.show(self.run_id))

    def test_cancel_paused_task_cannot_be_reversed_by_stale_click(self):
        self.cfg['interruption_retries'] = 0
        self.execute()
        before = self.notice()
        self.assertEqual(self.db.cancel(self.run_id), 2)
        with self.assertRaises(ValueError):
            recovery.resume(self.db,*self.key,before['version'])
        self.assertIsNone(self.db.claim())

    def test_no_retry_for_rejection_or_safety_error(self):
        self.execute('sensitive_or_protocol')
        self.assertEqual(self.db.get(self.key)['state'], 'blocked')
        self.assertNotIn('interruptions', self.db.show(self.run_id))

    def test_unsafe_partial_work_never_sent(self):
        self.execute(check=lambda work: (work/'b.py').write_text('not authorized\n'))
        self.assertEqual(self.db.get(self.key)['reason'], 'interruption_checkpoint_failed')
        self.assertNotIn('interruptions', self.db.show(self.run_id))

    def test_tampered_checkpoint_cannot_resume(self):
        self.cfg['interruption_retries'] = 0
        self.execute(change='x = 3\n')
        (engine.result_dir(self.db, self.key)/'s1'/'candidate.patch').write_bytes(b'')
        with self.assertRaises(ValueError):
            recovery.resume(self.db,*self.key,self.notice()['version'])
        self.assertEqual(self.db.get(self.key)['state'], 'paused')

    def test_transient_http_failure_uses_recorded_status(self):
        sid = self.db.ledger.current_session(*self.key)['session_id']
        for status in (400,401,403,429,502,503,504):
            req = self.db.ledger.begin_request(sid)
            self.db.ledger.finish_request(req, terminal='error', upstream_status=status)
            self.assertEqual(recovery.classify(self.db, sid,'upstream_error'),
                             'http_'+str(status) if status>=500 else None)
        self.db.meta('retry_after:'+sid, 9000000000)
        self.execute('upstream_error')
        self.assertEqual(self.notice()['reason'], 'http_504')
        self.assertIsNone(self.notice()['next_at'])
        self.assertIsNone(self.db.claim())
        self.assertEqual(self.notice()['state'],'paused')

    def test_paused_parent_does_not_block_unrelated_work(self):
        other = self.submit()
        self.cfg['interruption_retries']=0
        self.execute()
        self.assertEqual(self.db.claim(), (other, 'A'))
        self.assertEqual(self.db.get((self.run_id,'B'))['state'],'queued')
