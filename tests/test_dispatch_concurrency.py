"""Drive the normal scheduler with held workers and an offline account reader."""
from concurrent.futures import Future
from contextlib import ExitStack
from datetime import datetime
import time
from unittest.mock import patch

from relay import account, engine, guard, media, retention
from tests.test_account import make_snapshot
from tests.test_core import Fixture, seed, task


class DispatchConcurrency(Fixture):
    def setUp(self):
        super().setUp()
        self.cfg.update(account_interval=60, local_limit=2, cpu_limit=1)
        self.now = int(time.time())
        self.cap = 2
        self.occupied = 0
        self.cores = 8
        self.pending = {}
        self.started = []

    def batch(self):
        spec = self.spec(task(), task('B', 'b.py'), task('C', 'c.py'))
        spec['paths'].append('c.py')
        return self.db.submit(spec, self.cfg, lambda _: None, seed)

    def account_read(self):
        if self.cap is None:
            return dict(ok=False, error='timeout')
        stamp = datetime.fromtimestamp(self.now, account.SHANGHAI_TZ).isoformat()
        return dict(ok=True, **make_snapshot(observed_at=stamp, limit=self.cap,
                                             in_progress=self.occupied, judgment_rows=[],
                                             effective_tier='new',authorization_status='active',
                                             amount_cents=60000,inherited=True,lifetime_cost_micros=10000,
                                             current_period_balance_cents=59999,balance_basis='inherited_lifetime_bound' ))

    def submit_work(self, fn, *args):
        future = Future()
        if fn is engine.job:
            key = args[1]
            self.started.append(key)
            self.pending[key] = future
        else:
            # Make every account sample deterministic without launching a browser.
            future.set_result(fn(*args))
        return future

    def finish(self, key):
        self.db.finish(key, 'done', 'verified')
        self.pending.pop(key).set_result(key[0])

    def run_cycles(self, inspect):
        """Advance the actual daemon by one iteration at each yield in inspect."""
        cycles = iter(inspect)

        def after_cycle(_):
            self.assertIsNone(self.db.meta('last_failure'))
            next(cycles)

        with ExitStack() as stack:
            def mock(obj, attr, **kw):
                return stack.enter_context(patch.object(obj, attr, **kw))

            mock(engine, 'Store', return_value=self.db)
            mock(engine, 'config', return_value=self.cfg)
            mock(engine, 'key_material', return_value='fixture')
            mock(engine, 'integrate')
            from relay import rule_watch
            mock(rule_watch, 'refresh')
            mock(guard, 'ready', return_value=True)
            mock(guard, 'pin', return_value=self.cfg)
            mock(guard.os, 'cpu_count', side_effect=lambda: self.cores)
            mock(media, 'expire')
            mock(retention, 'expire')
            mock(account, 'read_status', side_effect=self.account_read)
            mock(time, 'time', side_effect=lambda: self.now)
            mock(time, 'sleep', side_effect=after_cycle)
            # Keep each job pending until the test releases that exact slot.
            pool = mock(engine.concurrent.futures, 'ThreadPoolExecutor')
            pool.return_value.__enter__.return_value.submit.side_effect = self.submit_work
            with self.assertRaises(StopIteration):
                engine.daemon()

    def test_three_independent_tasks_share_two_slots_even_while_waiting(self):
        run = self.batch()
        a, b, c = [(run, letter) for letter in 'ABC']

        def check():
            self.assertEqual(self.started, [a, b])
            self.assertEqual(self.db.get(c)['session'], 0)
            self.db.change(a, state='waiting', question='decision')
            yield
            self.assertEqual(self.started, [a, b])
            self.assertEqual(self.db.get(c)['state'], 'queued')
            self.finish(b)
            yield
            self.assertEqual(self.started, [a, b, c])
            self.assertEqual(set(self.pending), {a, c})
            self.assertEqual(self.db.get(a)['state'], 'waiting')

        self.run_cycles(check())

    def test_delayed_platform_release_resumes_the_original_queued_task_once(self):
        run = self.batch()
        a, b, c = [(run, letter) for letter in 'ABC']

        def check():
            self.assertEqual(self.started, [a, b])
            self.finish(a)
            # The account page can report more sessions than its current cap.
            self.occupied = 7
            self.now += 191
            yield
            self.assertEqual(self.started, [a, b])
            self.assertEqual(self.db.get(b)['state'], 'running')
            self.finish(b)
            self.occupied = 19
            self.now += 61
            yield
            self.assertEqual(self.pending, {})
            self.assertEqual(self.db.get(c)['session'], 0)
            self.occupied = 0
            self.now += 30
            yield
            # Local completion alone must not override the previous sample.
            self.assertEqual(self.db.get(c)['state'], 'queued')
            self.assertEqual(self.started, [a, b])
            self.now += 31
            yield
            self.assertEqual(set(self.pending), {c})
            self.assertEqual(self.db.get(c)['session'], 1)
            yield
            self.assertEqual(self.started, [a, b, c])

        self.run_cycles(check())

    def test_deferred_retry_respects_time_and_dispatch_capacity(self):
        run = self.submit(task(), task('B','b.py',['A']))
        a,b = (run,'A'),(run,'B')

        def check():
            self.assertEqual(self.started,[a])
            self.db.finish(a,'blocked','timeout',interruption=dict(limit=2))
            self.pending.pop(a).set_result(run)
            self.now += 9
            yield
            self.assertEqual(self.started,[a])
            self.now += 2
            self.cfg['enabled'] = False
            yield
            self.assertEqual(self.started,[a])
            self.cfg['enabled'] = True
            yield
            self.assertEqual(self.started,[a,a])
            self.assertEqual(self.db.get(b)['session'],0)
            self.finish(a)
            yield
            self.assertEqual(self.started,[a,a,b])

        self.run_cycles(check())

    def test_handoff_and_overlapping_writers_must_reenter_normal_queue(self):
        # The second writer must wait for the first writer's successor. A
        # disjoint job can occupy the other slot during both sessions.
        run = self.submit(task(), task('B', 'a.py'), task('C', 'b.py'))
        a, b, c = [(run, letter) for letter in 'ABC']

        def check():
            self.assertEqual(self.started, [a, c])
            self.db.finish(a, 'queued', 'handoff')
            self.pending.pop(a).set_result(run)
            self.cfg['local_limit'] = 1
            yield
            self.assertEqual(self.db.get(a)['session'], 1)
            self.assertEqual(self.db.get(b)['state'], 'queued')
            self.finish(c)
            yield
            self.assertEqual(self.started, [a, c, a])
            self.assertEqual(self.db.get(a)['session'], 2)
            self.finish(a)
            yield
            self.assertEqual(self.started, [a, c, a, b])

        self.run_cycles(check())

    def test_platform_room_and_reduced_capacity_apply_across_runs(self):
        first = self.submit()
        second = self.submit()
        self.cfg['local_limit'] = 8
        self.occupied = 1

        def check():
            self.assertEqual(self.started, [(first, 'A')])
            self.cap, self.occupied = 1, 0
            self.now += 61
            yield
            self.assertEqual(self.db.get((first, 'A'))['state'], 'running')
            self.assertEqual(self.db.get((second, 'A'))['state'], 'queued')
            self.finish((first, 'A'))
            self.cap = None
            self.now += 61
            yield
            self.assertEqual(self.started, [(first, 'A')])
            self.cap = 1
            self.now += 61
            yield
            self.assertEqual(self.started, [(first, 'A'), (second, 'A')])

        self.run_cycles(check())

    def test_cpu_and_live_local_limit_never_expand_platform_room(self):
        run = self.batch()
        self.cfg['local_limit'] = self.cap = 8
        self.cores = 1

        def check():
            self.assertEqual(self.started, [(run, 'A')])
            self.cfg['local_limit'], self.cores = 2, 8
            yield
            self.assertEqual(self.started, [(run, 'A'), (run, 'B')])
            self.cfg['local_limit'] = 1
            self.finish((run, 'A'))
            yield
            self.assertEqual(self.db.get((run, 'C'))['state'], 'queued')
            self.finish((run, 'B'))
            yield
            self.assertEqual(self.started, [(run, task) for task in 'ABC'])

        self.run_cycles(check())

    def owner_limit(self):
        from relay import route, account_sync
        self.cfg['api_base_url']='https://api.pirten.com/v1'
        args = dict(self.spec(task(), task('B','b.py'), task('C','c.py')), plan_id='example',
                    plan_version='1', source='main-controller', source_id='fixture')
        args['paths'].append('c.py')
        info=route.prepare(self.db, args, self.cfg, lambda _: None, seed)
        route.approve(self.db, info['consent_id'])
        run=route.submit(self.db, dict(args, consent=info['consent_id']), self.cfg,
                         lambda _: None, seed)['run']
        self.account_read=lambda: dict(ok=False,error='page_not_verified')
        with patch.object(account, 'read_status', side_effect=self.account_read):
            account_sync.tick(self.db,demand_interval=60)
        record=dict(run=run,source='operator',confirmed_at=self.now,expires_at=self.now+3600,
                    limit=2,endpoint=self.cfg['api_base_url'],model=self.cfg['model'],
                    tasks=dict(A=0,B=0,C=0),digest=info['plan_digest'],last_observed=None)
        self.db.meta('operator-admission',record)
        return run,record

    def test_explicit_run_limit_does_not_authorize_another_queue(self):
        other=self.batch()
        run,record=self.owner_limit()
        a,b,c=[(run,t) for t in 'ABC']
        def check():
            self.assertEqual(self.started,[a,b])
            self.assertIsNone(self.db.claim(admission=record))
            self.finish(a)
            yield
            self.assertEqual(self.started,[a,b,c])
            sid=self.db.ledger.current_session(*c)['session_id']
            self.assertEqual(self.db.meta('operator-admission:'+sid)['source'],'operator')
            self.finish(b)
            self.finish(c)
            yield
            self.assertEqual(self.db.get((other,'A'))['state'],'queued')
            self.assertEqual(self.db.meta('account')['error'],'page_not_verified')
        self.run_cycles(check())

    def test_invalid_or_expired_limit_and_upstream_hold(self):
        run,record=self.owner_limit()
        with patch.object(time,'time',return_value=self.now):
            self.assertEqual(engine.operator_admission(self.db,self.cfg),record)
            for field,value in [('digest','x'),('endpoint','x'),('limit',3),('limit',0),
                                ('expires_at',self.now),('model','x'),('source','x'),
                                ('confirmed_at',self.now+1),('last_observed','x')]:
                self.db.meta('operator-admission',dict(record,**{field:value}))
                self.assertIsNone(engine.operator_admission(self.db,self.cfg))
            self.db.meta('operator-admission',record)
            self.db.meta('hold:'+self.cfg['api_base_url'],{'code':'http_429'})
            self.assertIsNone(engine.operator_admission(self.db,self.cfg))
