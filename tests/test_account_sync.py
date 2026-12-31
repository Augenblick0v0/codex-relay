"""All reads use temporary databases and injected account data."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import threading
import time
from unittest.mock import patch

from relay import account, account_sync as sync, cli, engine
from relay import web
from tests.test_core import Fixture
from tests.test_account import make_snapshot


class Sync(Fixture):
    def setUp(self):
        super().setUp()
        self.now = int(time.time())
        self.cfg.update(enabled=False, local_limit=8)
        clock = patch('time.time', side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        read = patch.object(account, 'read_status', side_effect=self.good)
        self.reader = read.start()
        self.addCleanup(read.stop)

    def good(self, **kw):
        if 'amount_cents' not in kw:
            kw = dict({'effective_tier':'new','inherited':True,'amount_cents':50000,
                       'authorization_status':'active','current_period_balance_cents':49900,
                       'balance_basis':'inherited_lifetime_bound','lifetime_cost_micros':1000000}, **kw)
        return dict(ok=True, **make_snapshot(
            observed_at=datetime.fromtimestamp(self.now, account.SHANGHAI_TZ).isoformat(), **kw))

    def api(self, action='read', **payload):
        return sync.handle(self.db.root, action, payload)

    def timer(self, minutes, version=0):
        return self.api('settings', auto_minutes=minutes, version=version)

    def test_read_is_inert_and_cli_refresh_is_queued(self):
        self.assertEqual(self.api()['auto_minutes'], 0)
        self.assertEqual(self.api()['state'], 'idle')
        sync.tick(self.db)
        self.reader.assert_not_called()
        self.assertIsNone(self.db.meta('account_sync'))
        with patch.object(cli, 'config', return_value=self.cfg):
            self.assertFalse(cli.dispatch(self.db,'info',{})['enabled'])
            self.assertEqual(cli.dispatch(self.db,'account_refresh',{})['state'], 'queued')
            self.reader.assert_not_called()
            sync.tick(self.db)
            result = cli.dispatch(self.db,'info',{})['account_sync']
        self.assertTrue(result['fresh'])
        self.assertEqual(result['state'],'success')
        self.assertEqual(result['last_success']['limit'],2)
        self.assertEqual(result['last_success']['max_limit'],32)
        self.assertEqual(len(self.db.ledger.page('snapshots')['items']),1)
        self.assertIsNone(self.db.claim())

    def test_explicit_null_review_pair_is_fresh_and_limits_still_apply(self):
        self.reader.side_effect=lambda: self.good(next_review=None, threshold_percent=None)
        self.assertEqual(engine.available(self.db,self.cfg,0),2)
        view=self.api()
        self.assertTrue(view['fresh'])
        self.assertEqual(view['state'],'success')
        self.assertIsNone(view['last_success']['next_review'])
        self.assertIsNone(view['last_success']['threshold_percent'])
        self.assertEqual(view['last_success']['limit'],2)
        self.assertEqual(view['last_success']['max_limit'],32)
        self.assertEqual(engine.available(self.db,self.cfg,1),1)
        self.cfg['local_limit']=1
        self.assertEqual(engine.available(self.db,self.cfg,0),1)
        self.assertEqual(engine.available(self.db,self.cfg,1),0)
        self.assertEqual(self.reader.call_count,1)

    def test_single_null_review_pair_is_still_invalid_snapshot(self):
        self.reader.side_effect=lambda: self.good(next_review=None)
        self.assertEqual(engine.available(self.db,self.cfg,0),0)
        view=self.api()
        self.assertEqual(view['state'],'failed')
        self.assertEqual(view['error_code'],'invalid_snapshot')
        self.assertFalse(view['fresh'])

    def test_duplicates_manual_and_timer_coalesce_with_demand(self):
        self.timer(1)
        with ThreadPoolExecutor(max_workers=5) as pool:
            results=list(pool.map(lambda _:self.api('refresh'), range(8)))
            self.assertTrue(all(r['state']=='queued' for r in results))
            list(pool.map(lambda i:sync.tick(self.db,demand_interval=60 if i%2 else None),range(8)))
        self.reader.assert_called_once()
        self.assertEqual(self.api('refresh')['state'],'success')
        self.assertEqual(self.api()['retry_at'], self.now+60)
        self.assertEqual(self.api()['next_at'], self.now+60)
        self.now+=59
        sync.tick(self.db)
        self.reader.assert_called_once()
        self.now+=1
        sync.tick(self.db)
        self.assertEqual(self.reader.call_count,2)
        self.timer(0,1)
        self.now+=130
        sync.tick(self.db)
        self.assertFalse(self.api()['fresh'])
        self.assertEqual(self.reader.call_count,2)
        self.assertIsNone(self.api()['next_at'])

    def test_nonblocking_reader_and_settings_updated_while_collecting(self):
        started=threading.Event()
        resume=threading.Event()
        def wait():
            started.set()
            if not resume.wait(4):
                raise ValueError()
            return self.good()
        self.reader.side_effect=wait
        self.timer(5)
        with ThreadPoolExecutor(1) as pool:
            job=sync.tick(self.db,pool)
            self.assertTrue(started.wait(2))
            try:
                self.assertEqual(self.api('refresh')['state'],'running')
                self.assertEqual(self.timer(0,1)['auto_minutes'],0)
                self.assertIsNone(sync.tick(self.db,pool))
                self.assertEqual(engine.available(self.db,self.cfg,0,pool),0)
            finally:
                resume.set()
            job.result(timeout=3)
        self.assertTrue(self.api()['fresh'])
        self.assertEqual(self.api()['auto_minutes'],0)
        self.reader.assert_called_once()

    def test_login_failure_holds_auto_and_demand_until_manual(self):
        self.timer(1)
        sync.tick(self.db)
        self.now+=60
        self.reader.side_effect=lambda:dict(ok=False,error='needs_interactive_login',detail='PRIVATE')
        sync.tick(self.db)
        view=self.api()
        self.assertFalse(view['fresh'])
        self.assertIsNone(view['next_at'])
        self.assertEqual(view['last_success']['limit'],2)
        self.assertFalse(self.db.meta('account')['ok'])
        self.now+=200
        sync.tick(self.db)
        self.assertEqual(engine.available(self.db,self.cfg,0),0)
        self.assertEqual(self.reader.call_count,2)
        self.reader.side_effect=self.good
        self.api('refresh')
        sync.tick(self.db)
        self.assertEqual(engine.available(self.db,self.cfg,0),2)
        self.assertTrue(self.api()['fresh'])
        self.assertNotIn(b'PRIVATE',self.db.path.read_bytes())

    def test_unknown_fields_and_invalid_or_stale_stats_cannot_grant_slots(self):
        self.timer(1)
        for result in [self.good(extra='PRIVATE',pass_rate='100%'), self.good(pass_rate='PRIVATE'),
                       dict(self.good(),observed_at='2020-01-01T00:00:00+00:00'),
                       dict(self.good(),observed_at='2099-01-01T00:00:00+00:00'),
                       dict(ok=False,error='PRIVATE'),RuntimeError('PRIVATE')]:
            self.reader.side_effect=[result]
            sync.tick(self.db)
            self.assertNotIn(b'PRIVATE', self.db.path.read_bytes())
            if isinstance(result,dict) and 'extra' in result:
                self.assertEqual(engine.available(self.db,self.cfg,0),2)
            else:
                self.assertEqual(engine.available(self.db,self.cfg,0),0)
                self.assertFalse(self.api()['fresh'])
            self.now+=60

    def test_manual_queue_and_running_lease_expiry(self):
        self.api('refresh')
        self.now+=100
        sync.tick(self.db)
        self.reader.assert_not_called()
        self.assertEqual(self.api()['error_code'],'interrupted')
        self.api('refresh')
        started=sync._claim(self.db,None)
        self.now+=100
        sync.tick(self.db)
        self.assertEqual(self.api()['error_code'],'interrupted')
        sync._collect(self.db,started)
        self.assertEqual(self.api()['state'],'failed')
        self.assertFalse(self.api()['fresh'])

    def test_unverified_page_throttles_all_readers_across_restart(self):
        self.timer(1)
        sync.tick(self.db)
        self.now += 60
        self.reader.side_effect = lambda: dict(ok=False, error='page_not_verified')
        for n, delay in enumerate((300, 900, 1800, 1800), 2):
            sync.tick(self.db, demand_interval=60)
            self.assertEqual(self.reader.call_count, n)
            view = self.api()
            self.assertEqual(view['state'], 'failed')
            self.assertFalse(view['fresh'])
            self.assertEqual(view['next_at'], self.now + delay)
            self.assertEqual(view['retry_at'], self.now + delay)
            self.db = type(self.db)(self.db.root)
            self.now += delay - 1
            self.assertEqual(self.api('refresh')['state'], 'failed')
            self.assertEqual(engine.available(self.db, self.cfg, 0), 0)
            self.assertEqual(self.reader.call_count, n)
            self.now += 1
        self.reader.side_effect = self.good
        self.assertEqual(self.api('refresh')['state'], 'queued')
        sync.tick(self.db)
        self.assertTrue(self.api()['fresh'])
        self.assertEqual(self.api()['retry_at'], self.now + 60)
        self.assertEqual(engine.available(self.db, self.cfg, 0), 2)
        self.reader.side_effect = lambda: dict(ok=False, error='page_not_verified')
        self.now += 60
        sync.tick(self.db)
        self.assertEqual(self.api()['retry_at'], self.now + 300)

    def test_unchanged_excess_activity_slows_demand_without_granting_room(self):
        self.reader.side_effect = lambda: self.good(limit=2, in_progress=19)
        for _ in range(3):
            self.assertEqual(engine.available(self.db, self.cfg, 0), 0)
            self.now += 60
        self.assertEqual(self.reader.call_count, 3)
        self.reader.side_effect = self.good
        self.assertEqual(engine.available(self.db, self.cfg, 0), 0)
        self.now += 239
        self.assertEqual(engine.available(self.db, self.cfg, 0), 0)
        self.assertEqual(self.reader.call_count, 3)
        self.now += 1
        self.assertEqual(engine.available(self.db, self.cfg, 0), 2)
        self.assertEqual(self.reader.call_count, 4)
        self.now += 60
        self.assertEqual(engine.available(self.db, self.cfg, 1), 1)
        self.assertEqual(self.reader.call_count, 5)

    def test_capacity_changes_and_manual_sample_do_not_inherit_demand_delay(self):
        for progress in (19, 19, 20, 20, 20):
            self.reader.side_effect = lambda: self.good(limit=2, in_progress=progress)
            self.assertEqual(engine.available(self.db, self.cfg, 0), 0)
            self.now += 60
        self.assertEqual(self.reader.call_count, 5)
        self.reader.side_effect = self.good
        self.assertEqual(self.api('refresh')['state'], 'queued')
        sync.tick(self.db)
        self.assertEqual(engine.available(self.db, self.cfg, 0), 2)
        self.assertEqual(self.reader.call_count, 6)

    def test_real_broker_module_and_shared_read_before_dispatch(self):
        def call(action, **payload):
            with patch.object(web, 'ROOT', self.db.root):
                return web.operation(dict(op='account_sync',action=action,payload=payload))
        self.assertEqual(call('read')['state'], 'idle')
        self.assertEqual(call('settings',version=0,auto_minutes=1)['auto_minutes'], 1)
        self.assertEqual(call('refresh')['state'], 'queued')
        sync.tick(self.db)
        self.assertEqual(call('read')['last_success']['limit'], 2)
        self.assertIsNotNone(sync.dispatch_snapshot(self.db, 110))
        self.now+=60
        self.assertEqual(call('refresh')['state'], 'queued')
        self.assertIsNone(sync.dispatch_snapshot(self.db, 110))
        sync.tick(self.db)
        self.assertEqual(sync.dispatch_snapshot(self.db, 110)['limit'], 2)

    def test_only_closed_settings_and_versioned_updates(self):
        for invalid in [1.0,True,None,'1',-1,2,120]:
            with self.assertRaises(ValueError):
                self.timer(invalid)
        with self.assertRaises(ValueError):
            self.api('refresh',url='https://example.org')
        with self.assertRaises(ValueError):
            self.api('settings',version=0,auto_minutes=1,url='x')
        self.timer(15)
        with self.assertRaises(ValueError):
            self.timer(5)
        self.assertEqual(self.api()['auto_minutes'],15)
        self.assertEqual(self.api()['version'],1)
        self.reader.assert_not_called()


class DomainFreshnessTests(Sync):
    def test_summary_and_judgment_domains_are_reported_separately(self):
        self.reader.side_effect = lambda: self.good(judgment_rows=[])
        self.api('refresh')
        sync.tick(self.db)
        view = self.api()
        self.assertTrue(view['summary_fresh'])
        self.assertTrue(view['judgment_fresh'])
        self.assertEqual(view['failure_stage'], '')
        self.assertTrue(view['domains']['summary']['fresh'])
        self.assertTrue(view['domains']['judgment']['fresh'])

        self.now += 60
        self.reader.side_effect = lambda: self.good(judgment_rows='broken')
        self.api('refresh')
        sync.tick(self.db)
        view = self.api()
        self.assertEqual(view['state'], 'success')
        self.assertTrue(view['summary_fresh'])
        self.assertFalse(view['judgment_fresh'])
        self.assertEqual(view['judgment_error'], 'detail_unavailable')
        self.assertEqual(view['failure_stage'], 'judgment')
        self.assertEqual(view['domains']['judgment']['failure_stage'], 'detail_unavailable')

    def test_page_failure_stage_reaches_reader_and_view(self):
        self.api('refresh')
        sync.tick(self.db)
        self.now += 60
        self.reader.side_effect = lambda: dict(ok=False, error='page_not_verified', stage='summary')
        self.api('refresh')
        sync.tick(self.db)
        view = self.api()
        self.assertEqual(view['state'], 'failed')
        self.assertEqual(view['failure_stage'], 'summary')
        self.assertEqual(view['domains']['summary']['failure_stage'], 'summary')
        self.assertFalse(view['summary_fresh'])

    def test_unknown_authorization_does_not_dispatch(self):
        self.reader.side_effect = lambda: self.good(authorization_status='unknown')
        self.assertEqual(engine.available(self.db, self.cfg, 0), 0)
        self.assertEqual(self.api()['state'], 'success')
        self.now += 60
        self.reader.side_effect = lambda: self.good(authorization_status='active')
        self.assertEqual(engine.available(self.db, self.cfg, 0), 2)
        self.assertEqual(self.api()['last_success']['authorization_status'], 'active')

    def test_optional_reader_fields_are_kept_in_last_success(self):
        self.reader.side_effect = lambda: self.good(
            reader_version='pirten-visible-v2', language='zh', layout='zh-first-review-v1',
            field_count=14, structure_fingerprint='5f67a119cf80ed38', effective_tier='new',
            amount_cents=72500, current_period_balance_cents=None)
        self.api('refresh')
        sync.tick(self.db)
        last = self.api()['last_success']
        self.assertEqual(last['layout'], 'zh-first-review-v1')
        self.assertEqual(last['amount_cents'], 72500)
        self.assertIsNone(last['current_period_balance_cents'])
        self.assertEqual(engine.available(self.db, self.cfg, 0), 0)
