"""Offline fixtures for Pirten's visible rows, post-session polling and ledger."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from relay import account, account_sync, cli, dashboard, judgment, ledger
from relay.store import Store
from tests.test_account import completed, make_snapshot
from tests.test_core import Fixture

STAMP = int(datetime(2026, 1, 1, 12, 30, tzinfo=account.SHANGHAI_TZ).timestamp())
ITEM = '合格 用户 3 轮 · 助手 79 轮 冷静期内 录制 2026-01-01 12:30 结算 2026-01-01 12:31'
OTHER = '不计入 用户 2 轮 · 助手 0 轮 不予采用 录制 2026-01-01 12:29 本步模型未思考（不计入通过率）'


def sample(state='passed', minute=STAMP, turns=79, **extra):
    return dict(recorded_at=minute, user_turns=3, assistant_turns=turns, state=state, **extra)


class Page(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Exercise the exact parser shipped in the standalone sandboxed helper.
        path = Path(__file__).resolve().parents[1]/'deploy'/'pirten-browser-status'
        body = path.read_text().split('# BEGIN visible verdict parser',1)[1].split('\n',1)[1]
        code = body.split('# END visible verdict parser',1)[0]
        ns = {}
        exec('import datetime, re\n' + code, ns)
        cls.parse = staticmethod(ns['verdicts'])

    def test_material_verdict_keeps_only_the_reason_code(self):
        result = ITEM.replace('合格', '未通过').replace('冷静期内', '不予采用')
        rows = self.parse('会话操作 ' + result + ' 保密内容 SAMPLE_BODY 最近 20 条判卷明细')
        self.assertEqual(rows[0]['reason'], 'restricted_material')
        self.assertNotIn('SAMPLE_BODY', json.dumps(rows))
        self.assertEqual(rows, judgment.normalize(rows, STAMP+120))

    def test_overlapping_views_and_sensitive_text(self):
        text = '私有信息 会话操作 2 条 ' + ITEM + ' PRIVATE ' + OTHER + ' 最近 20 条判卷明细 ' + ITEM
        rows = self.parse(text)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0],sample(phase='cooling',settled_at=STAMP+60,reason=''))
        self.assertEqual(rows[1]['reason'],'no_reasoning')
        self.assertNotIn('PRIVATE',json.dumps(rows,ensure_ascii=False))
        self.assertEqual(rows, judgment.normalize(rows, STAMP+120))

    def test_each_view_can_contain_distinct_identical_rows(self):
        for a,b,n in [(1,2,2),(2,1,2),(2,2,2),(0,1,1),(1,1,1)]:
            text = '会话操作 ' + (ITEM+' ')*a + '最近 20 条判卷明细 ' + (ITEM+' ')*b
            self.assertEqual(len(self.parse(text)),n)

    def test_unverified_layout_and_conflicting_results(self):
        self.assertIsNone(self.parse(ITEM))
        head = '最近 20 条判卷明细 '
        self.assertIsNone(self.parse(head+ITEM.replace('合格','未知')))
        self.assertIsNone(self.parse(head+ITEM.replace('助手','变化')))
        self.assertEqual(self.parse(head+'暂无记录'),[])
        bad = ITEM.replace('合格','未通过')+' 工具调用不足 PRIVATE'
        rows = self.parse('会话操作 '+ITEM+' '+head+bad)
        self.assertEqual([(r['state'],r['reason']) for r in rows],[('passed',''),('failed','tools')])

    def test_invalid_fields_never_return_raw_text(self):
        for key, value in [('user_turns',True),('assistant_turns',-1),('recorded_at',STAMP+1),
                           ('recorded_at',STAMP+60),('recorded_at',None),('state','invalid'),
                           ('state',{}),('phase',[]),('reason','PRIVATE'),('reason',{}),
                           ('settled_at',STAMP-judgment.WINDOW-60),('settled_at','PRIVATE'),('settled_at',True)]:
            with self.subTest(key=key):
                self.assertIsNone(judgment.normalize([dict(sample(),**{key:value})],STAMP))
        for rows in ['PRIVATE', {}, [1], [sample()]*201, None]:
            self.assertIsNone(judgment.normalize(rows,STAMP))

    def test_completed_grade_can_settle_before_last_recording(self):
        row = sample(settled_at=STAMP-60, phase='check', reason='')
        self.assertEqual(judgment.normalize([row], STAMP), [row])
        for bad in [dict(row, state='pending'), dict(row, settled_at=STAMP+60),
                    dict(row, settled_at=STAMP-1)]:
            self.assertIsNone(judgment.normalize([bad], STAMP))

    def test_browser_contract_is_closed(self):
        for row in (sample(extra='PRIVATE'),sample(phase='PRIVATE')):
            payload = make_snapshot(observed_at=datetime.fromtimestamp(STAMP,account.SHANGHAI_TZ).isoformat(),
                                    judgment_rows=[row], email='PRIVATE')
            with patch.object(account.subprocess,'run',return_value=completed(json.dumps(payload))):
                result = account.read_status()
            self.assertTrue(result['ok'])
            self.assertNotIn('PRIVATE',repr(result))
            self.assertEqual(result['judgment_rows'] is None, 'phase' in row)


class JudgmentFixture(Fixture):
    def setUp(self):
        super().setUp()
        self.now = STAMP + 120
        self.rows = [sample()]
        clock = patch('time.time', side_effect=lambda:self.now)
        clock.start()
        self.addCleanup(clock.stop)
        read = patch.object(account, 'read_status', side_effect=self.read)
        self.reader = read.start()
        self.addCleanup(read.stop)

    def read(self):
        observed = datetime.fromtimestamp(self.now,account.SHANGHAI_TZ).isoformat()
        return dict(ok=True,**make_snapshot(judged=2,passed=2,observed_at=observed,judgment_rows=self.rows))

    def seed(self, turns=79, minute=STAMP, provider='text', code=200, status='handoff_ready',
             ended=None, local_error=False):
        run = self.submit()
        key = self.db.claim()
        self.assertEqual(key,(run,'A'))
        sid = self.db.ledger.current_session(*key)['session_id']
        last = (minute+43)*10**9
        with self.db.tx() as sql:
            for i in range(turns+1):
                stamp = last-(turns-i)*10**9
                sql.execute("""INSERT INTO ledger_requests (session_id,ordinal,request_id,source_id,
                       sent,delivered,upstream_status,started_at,ended_at,terminal,meta)
                       VALUES (?,?,?,?,1,?,?,?,?,?,?)""",
                       (sid,i+1,sid+str(i),sid+str(i),int(not local_error),code,stamp-100,stamp,
                        'error' if local_error else 'complete',json.dumps(dict(provider=provider))))
        if status != 'running':
            self.db.finish(key,status,'handoff')
            with self.db.tx() as sql:
                sql.execute('UPDATE ledger_sessions SET ended_at=? WHERE session_id=?',
                            ((ended or self.now-1)*10**9,sid))
        return sid

    def view(self, action='read', **kw):
        return account_sync.handle(self.db.root,action,kw)

    def tick(self, step=0, manual=False):
        self.now+=step
        if manual:
            self.view('refresh')
        account_sync.tick(self.db)

    def grade(self, sid):
        return judgment.public_states(self.db.root,[sid]).get(sid)


class Check(JudgmentFixture):
    def test_first_timer_last_call_minute_and_restart(self):
        sid=self.seed()
        self.assertEqual(self.view()['judgment_minutes'],5)
        self.assertIsNone(self.grade(sid))
        self.tick()
        self.assertEqual(self.grade(sid)['state'],'pending')
        self.assertEqual(self.view()['judgment_pending'],1)
        self.assertEqual(self.view()['judgment_next_at'],self.now+299)
        self.assertEqual(len(judgment.pending_rows(self.db.root)),1)
        self.tick(298)
        self.reader.assert_not_called()
        self.db=Store(self.db.root)
        self.tick(1)
        self.reader.assert_called_once()
        self.assertEqual(self.grade(sid)['state'],'passed')
        self.assertEqual(self.grade(sid)['match'],'minute_turns')
        self.assertEqual(self.view()['judgment_pending'],0)
        self.assertIsNone(self.view()['judgment_next_at'])
        self.assertFalse(judgment.pending_rows(self.db.root))
        self.assertNotIn('judgment_rows',self.db.meta('account'))
        self.assertNotIn('judgment_rows',json.dumps(self.db.ledger.page('snapshots')))
        self.db=Store(self.db.root)
        self.tick(600)
        self.reader.assert_called_once()
        session=self.db.ledger.session(sid)
        self.assertEqual(session['state'],'handoff_ready')
        self.assertEqual(session['platform_status'],'passed')
        self.assertEqual(session['judgment_id'],self.db.ledger.judgments()[0]['judgment_id'])
        result=cli.status(self.db,session['run'])
        self.assertEqual(result['jobs'][0]['judgment_sync'],self.grade(sid))
        self.assertEqual(result['history'][0]['judgment_sync'],self.grade(sid))
        self.assertEqual(result['coordination']['platform'],'recorded')

    def test_skips_main_provider_rejected_and_active(self):
        ids=[self.seed(0,provider='main_codex'),self.seed(0,code=403),
             self.seed(0,status='running'),self.seed(0,provider='vision')]
        self.tick(600)
        self.reader.assert_not_called()
        self.assertEqual(self.view()['judgment_pending'],0)
        self.assertFalse(judgment.public_states(self.db.root,ids))

    def test_excluded_and_local_error_are_separate(self):
        sid=self.seed(0,local_error=True,status='blocked')
        self.rows=[sample('excluded',turns=0,phase='unused',reason='no_reasoning')]
        self.tick(300)
        row=self.db.ledger.judgments()[0]
        self.assertIsNone(row['passed'])
        self.assertEqual(row['state'],'excluded')
        self.assertIn('未思考',self.grade(sid)['reason'])
        self.assertEqual(self.db.ledger.session(sid)['state'],'blocked')
        self.assertIsNone(self.view()['judgment_next_at'])

    def test_repeated_and_regraded_preserve_history(self):
        sid=self.seed()
        self.tick(300)
        self.rows=[sample(phase='confirmed',extra='PRIVATE')]
        self.tick(60,True)
        self.assertEqual(len(self.db.ledger.judgments()),1)
        self.assertEqual(self.grade(sid)['phase'],'confirmed')
        self.rows=[sample('failed',reason='instructions')]
        self.tick(60,True)
        self.assertEqual(self.grade(sid)['state'],'failed')
        self.assertEqual(self.db.ledger.session(sid)['platform_status'],'failed')
        self.assertEqual([(x['version'],x['passed']) for x in self.db.ledger.judgments()],[(1,1),(2,0)])
        for rows in ([],[sample('pending')],None,[sample(),sample()]):
            self.rows=rows
            self.tick(60,True)
        self.assertEqual(self.grade(sid)['state'],'failed')
        self.assertEqual(len(self.db.ledger.judgments()),2)
        self.assertNotIn(b'PRIVATE',self.db.path.read_bytes())

    def test_collision_on_either_side_never_guesses(self):
        sids = [self.seed(1),self.seed(1),self.seed(2),self.seed(3)]
        self.rows=[sample(turns=1),sample(turns=2),sample(turns=2),sample(turns=3,minute=STAMP-60)]
        self.tick(300)
        self.assertEqual([self.grade(sid)['state'] for sid in sids],
                         ['ambiguous','ambiguous','ambiguous','unmatched'])
        self.assertFalse(self.db.ledger.judgments())
        self.assertEqual(self.view()['judgment_pending'],4)
        self.rows=[sample(turns=2)]
        self.tick(300)
        self.assertEqual(self.grade(sids[2])['state'],'passed')
        self.assertEqual(self.view()['judgment_pending'],3)

    def test_session_ending_during_browser_read_also_blocks_a_collision(self):
        first = self.seed()
        self.now += 300
        started = account_sync._claim(self.db, None)
        self.assertEqual(started, self.now)
        self.now += 5
        second = self.seed()
        account_sync._collect(self.db, started)
        self.assertEqual(self.grade(first)['state'], 'ambiguous')
        self.assertEqual(self.grade(second)['state'], 'pending')
        self.assertIsNone(self.grade(second)['checked_at'])
        self.assertEqual(self.view()['judgment_pending'], 2)
        self.assertFalse(self.db.ledger.judgments())

    def test_dashboard_and_ledger_agree_across_a_regrade(self):
        sid = self.seed()
        root = self.db.root
        self.tick()
        self.assertEqual(dashboard.todos(root, self.repo)['counts']['pending_judgment'], 1)
        for state, phase, reason in [('passed', 'cooling', ''), ('failed', 'confirmation', 'tools')]:
            self.rows = [sample(state, phase=phase, reason=reason, settled_at=STAMP+60)]
            self.tick(300, manual=state=='failed')
            row = dashboard.sessions_page(root)['sessions'][0]
            detail = dashboard.session_detail(root, sid, conf=self.repo)
            self.assertEqual(row['judgment_sync'], self.grade(sid))
            self.assertEqual(detail['judgment_sync'], self.grade(sid))
            self.assertEqual(detail['judgment_sync']['phase'], phase)
            self.assertEqual(detail['judgment_sync']['settled_at'], STAMP+60)
            self.assertEqual(detail['judgment_sync']['reason'], judgment.REASONS[reason])
            self.assertEqual(row['judgment']['result'], state)
            self.assertEqual(detail['judgment']['result'], state)
            self.assertTrue(detail['interventions']['platform_judged'])
            self.assertEqual(dashboard.todos(root, self.repo)['counts']['pending_judgment'], 0)
        self.assertEqual([j['result'] for j in detail['judgments']], ['failed', 'passed'])

    def test_data_missing_stale_or_invalid_is_not_failure_of_the_session(self):
        sid=self.seed()
        self.rows=None
        self.tick(300)
        self.assertTrue(self.view()['fresh'])
        self.assertEqual(self.view()['judgment_error'],'detail_unavailable')
        self.assertEqual(self.grade(sid)['state'],'error')
        self.rows=[sample(phase='PRIVATE')]
        self.tick(300)
        self.assertNotIn(b'PRIVATE',self.db.path.read_bytes())
        self.assertFalse(self.db.ledger.judgments())
        self.rows=[sample()]
        self.reader.side_effect=[self.read()]
        self.tick(60,True)
        self.assertEqual(self.grade(sid)['state'],'error')
        self.reader.side_effect=self.read
        self.rows=[sample('pending')]
        self.tick(300)
        self.assertEqual(self.grade(sid)['state'],'pending')
        self.rows=[sample()]
        self.tick(300)
        self.assertEqual(self.grade(sid)['state'],'passed')

    def test_login_pauses_until_manual_read(self):
        sid=self.seed()
        self.reader.side_effect=lambda:dict(ok=False,error='needs_interactive_login')
        self.tick(300)
        self.assertIsNone(self.view()['judgment_next_at'])
        self.assertEqual(self.view()['judgment_error'],'needs_interactive_login')
        self.tick(400)
        self.reader.assert_called_once()
        self.reader.side_effect=self.read
        self.tick(manual=True)
        self.assertEqual(self.grade(sid)['state'],'passed')
        self.assertFalse(self.view()['judgment_error'])

    def test_closed_settings_disable_and_legacy_clients(self):
        sid=self.seed()
        for bad in [True,1.0,None,2,3,90,'15']:
            with self.assertRaises(ValueError):
                self.view('settings',auto_minutes=0,version=0,judgment_minutes=bad)
        self.view('settings',auto_minutes=0,version=0,judgment_minutes=0)
        self.view('settings',auto_minutes=0,version=1)
        self.assertEqual(self.view()['judgment_minutes'],0)
        with self.assertRaises(ValueError):
            self.view('settings',auto_minutes=0,version=1,judgment_minutes=60)
        self.tick(500)
        self.reader.assert_not_called()
        self.assertIsNone(self.view()['judgment_next_at'])
        self.tick(manual=True)
        self.assertEqual(self.grade(sid)['state'],'passed')

    def test_shared_lease_and_one_browser_for_all(self):
        a,b=self.seed(4),self.seed(5)
        self.rows=[sample(turns=4),sample(turns=5)]
        self.now+=300
        self.view('settings',auto_minutes=1,version=0,judgment_minutes=1)
        self.view('refresh')
        with ThreadPoolExecutor(6) as p:
            list(p.map(lambda i:account_sync.tick(self.db,demand_interval=60 if i%2 else None),range(8)))
        self.reader.assert_called_once()
        self.assertEqual([self.grade(k)['state'] for k in (a,b)],['passed','passed'])
        self.assertEqual(self.view()['retry_at'],self.now+60)

    def test_cutoff_does_not_create_a_verdict(self):
        sid=self.seed()
        self.tick()
        self.tick(judgment.WINDOW-1)
        self.reader.assert_not_called()
        self.assertEqual(self.grade(sid)['state'],'expired')
        self.assertFalse(judgment.pending_rows(self.db.root))
        self.assertIsNone(self.view()['judgment_next_at'])
        self.assertFalse(self.db.ledger.judgments())
        self.tick(60,True)
        self.assertEqual(self.grade(sid)['state'],'passed')

    def test_transaction_failure_isolated_from_account_data(self):
        sid=self.seed()
        def fail_after_write(*a, **kw):
            original(*a,**kw)
            raise sqlite3.IntegrityError('PRIVATE')
        original=ledger.insert_judgment
        with patch.object(ledger,'insert_judgment',side_effect=fail_after_write):
            self.tick(300)
        self.assertEqual(self.view()['judgment_error'],'failed')
        self.assertTrue(self.view()['fresh'])
        self.assertFalse(self.db.ledger.judgments())
        self.assertEqual(self.db.ledger.session(sid)['platform_status'],'')
        self.tick(300)
        self.assertEqual(self.grade(sid)['state'],'passed')
