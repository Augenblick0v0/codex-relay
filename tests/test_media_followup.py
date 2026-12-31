"""Exercise authorized follow-up after a zero-usage, local-only refusal."""
import hashlib
import json
import time
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from relay import allocation, engine, followup, gateway, guard, retention, route, workspace
from tests.test_core import Fixture, seed, task
from tests.test_media_history import PNG_1X1_B64


class LocalRecovery(Fixture):
    def setUp(self):
        super().setUp()
        self.cfg.update(auto_start=True)
        args = dict(self.spec(task()), plan_id='example', plan_version='1', source='plan')
        run = route.dispatch_plan(self.db, args, self.cfg, lambda _: None, seed)['run']
        self.key = self.db.claim()
        self.cfg.update(pin=dict(manifest_id='pin', codex_version='client'),
                        authorization=route.check_run(self.db, run, self.cfg))
        self.sid = self.db.ledger.current_session(*self.key)['session_id']
        self.thread = str(uuid4())
        self.db.ledger.update_session(self.sid, thread_id=self.thread)
        self.enterContext(patch.object(guard, 'pin', return_value=self.cfg))
        self.enterContext(patch.object(retention, 'public_status', return_value=dict(
            state='retained', has_history=True, expires_at=int(time.time())+600)))
        self.enterContext(patch.object(retention, '_lookup', return_value={'session_id': self.sid}))
        self.enterContext(patch.object(retention, '_owned', return_value=dict(running=False, finished_at=1)))
        self.path = Path('sessions/2026/12/27/rollout-2026-12-27T01-02-03-'+self.thread+'.jsonl')
        self.rows = [
            dict(type='session_meta', payload=dict(id=self.thread)),
            dict(type='response_item', payload=dict(type='custom_tool_call', name='exec', call_id='c')),
            dict(type='event_msg', payload=dict(type='item_completed', turn_id='turn', item=dict(
                type='CommandExecution', status='completed', exit_code=0, aggregated_output=PNG_1X1_B64))),
            dict(type='response_item', payload=dict(type='custom_tool_call_output', call_id='c', output=[
                dict(type='input_text', text=json.dumps(dict(output=PNG_1X1_B64)))])),
            dict(type='event_msg', payload=dict(type='task_complete', turn_id='turn',
                error={'message':json.dumps(dict(error=dict(message='request_blocked')))})),
        ]
        self.enterContext(patch.object(retention, 'history', side_effect=lambda *_: (self.path, self.raw())))

        def guest(db, key, cfg, secret, work, gate_dir, prompt):
            (work/'a.py').write_text('x = 2\n')
            fields = dict(provider='text', phase='programming', model=cfg['model'])
            db.reserve(key, 1, 80)
            rid = db.ledger.begin_request(self.sid, turn_id='turn', meta=fields)
            db.ledger.finish_request(rid, sent=1, delivered=1, local_status=200, upstream_status=200,
                                     usage=dict(input_tokens=3, output_tokens=1, total_tokens=4))
            self.rid = db.ledger.begin_request(self.sid, turn_id='turn', meta=fields)
            eid = db.ledger.record_error(self.sid, self.rid, stage='preflight', code='request_blocked',confidence='local')
            db.ledger.finish_request(self.rid, sent=0, terminal='error', delivered=0, local_status=400,
                usage=dict(input_tokens=0,output_tokens=0,total_tokens=0,source='local'),error_id=eid)
            db.ledger.add_event(self.sid, 'thread', outcome='exited', meta={'exit': 0})
            return 'blocked', 'request_blocked'

        result = engine.execute(self.db, self.key, self.cfg, 'fixture', run=guest)
        self.db.finish(self.key, *result)
        folder = self.db.root/run/'A'
        candidate = self.root/'checked.patch'
        workspace.collect(folder/'base', folder/'s1/work', candidate, ['a.py'], gateway.check_text)
        self.item = dict(session_id=self.sid, version=self.db.get(self.key)['version'], withhold_media=True,
                         recovery_digest=hashlib.sha256(candidate.read_bytes()).hexdigest(),
                         feedback='Test the remaining edge cases. Do not print raw media.')

    def raw(self):
        return b'\n'.join(json.dumps(item).encode() for item in self.rows)

    def queue(self):
        return followup.enqueue(self.db, self.cfg, [self.item])

    def test_same_thread_real_budget_and_clean_restore(self):
        original = self.raw()
        requests = self.db.ledger.requests(self.sid)
        self.assertEqual(self.queue()['queued'], ['A'])
        with self.assertRaisesRegex(ValueError, 'stale_followup'):
            self.queue()
        self.assertEqual(self.db.claim(), self.key)
        current = self.db.ledger.current_session(*self.key)
        cfg, prompt = followup.pickup(self.db, self.key, current, self.cfg)
        self.assertEqual((cfg['resume']['calls'], cfg['stop_at']), (1,79))
        self.assertEqual(cfg['resume']['thread_id'], self.thread)
        self.assertIn('remaining edge cases', prompt)
        home = self.root/'relay-session-test/home/.codex'
        home.mkdir(parents=True)
        followup.restore(self.db, self.root, cfg['resume'])
        self.assertEqual(self.raw(),original)
        copy = (home/self.path).read_bytes()
        self.assertNotIn(PNG_1X1_B64.encode(), copy)
        self.assertIn(self.thread.encode(), copy)
        self.assertEqual(self.db.ledger.requests(self.sid),requests)
        self.assertEqual(allocation.successful(requests),1)
        self.rows[1]['payload']['input']='changed'
        with self.assertRaisesRegex(ValueError,'history_unavailable'):
            followup.restore(self.db, self.root, cfg['resume'])
        with self.assertRaisesRegex(ValueError,'followup_changed'):
            followup.pickup(self.db, self.key, current, self.cfg)

    def test_sent_or_charged_or_other_refusal_stays_blocked(self):
        rows = self.db.ledger.requests(self.sid)
        for change in [dict(sent=1),dict(delivered=1),dict(upstream_status=400),dict(total_tokens=1),
                       dict(meta=json.dumps(dict(json.loads(rows[-1]['meta']),block_rule='credential'))),
                       dict(error_id='unrelated'),dict(usage_verified=0)]:
            with self.subTest(change=change),patch.object(self.db.ledger,'requests',return_value=[rows[0],dict(rows[-1],**change)]):
                with self.assertRaises(ValueError):
                    self.queue()
        self.assertEqual(self.db.get(self.key)['state'],'blocked')

    def test_quota_resume_requires_proof_and_preserves_history(self):
        from relay import isolation
        self.rows[1]['payload']['input']='list files'
        self.rows[2]['payload']['item']['aggregated_output']='ok'
        self.rows[3]['payload']['output']='ok'
        self.rows[-1]['payload']['error']['message']=json.dumps(dict(error=dict(message='task_budget_unavailable')))
        key=isolation._digest('c')
        self.db.meta('isolation:'+self.sid,dict(version=1,isolated={},
            issued={key:isolation._call_digest(self.rows[1]['payload'])},outputs={key:isolation._digest('ok')}))
        prev=dict(self.db.ledger.session(self.sid),reason='task_budget_unavailable')
        rows=self.db.ledger.requests(self.sid)
        admission=dict(allowed=False,reason='snapshot_not_ok',request_id=self.rid)
        meta=dict(json.loads(rows[-1]['meta']),estimated_micros=0,sent_body_bytes=100,quota_admission=admission)
        errors=[dict(self.db.ledger.errors(self.sid,self.rid)[0],code='task_budget_unavailable')]
        def count(**change):
            last=dict(rows[-1],meta=json.dumps(meta));last.update(change)
            with patch.object(self.db.ledger,'requests',return_value=[rows[0],last]), patch.object(self.db.ledger,'errors',return_value=errors):
                return followup._counter(self.db,prev,self.cfg,interrupted=True)
        self.assertEqual(count(),1)
        for change in [dict(sent=1),dict(upstream_status=200),dict(usage_verified=0),dict(total_tokens=2),
                       dict(meta=json.dumps(dict(meta,quota_admission=dict(admission,reason='insufficient_quota')))),
                       dict(meta=json.dumps(dict(meta,quota_admission=dict(admission,allowed=True))))]:
            with self.assertRaises(ValueError):count(**change)
        self.assertEqual(followup._quota_history(self.db,prev),hashlib.sha256(self.raw()).hexdigest())
        self.rows[3]['payload']['output']='changed'
        with self.assertRaises(ValueError):followup._quota_history(self.db,prev)
        self.rows.pop(3)
        with self.assertRaises(ValueError):followup._quota_history(self.db,prev)

    def test_explicit_scope_and_paired_event_required(self):
        for key in ('withhold_media','recovery_digest','feedback'):
            with self.subTest(key=key),self.assertRaises(ValueError):
                followup.enqueue(self.db,self.cfg,[{k:v for k,v in self.item.items() if k!=key}])
        self.rows[2]['payload']['item']['aggregated_output'] += 'unrelated'
        with self.assertRaises(ValueError):
            self.queue()
        self.rows[2]['payload']['item']['aggregated_output'] = PNG_1X1_B64
        self.rows[1]['payload']['input'] = PNG_1X1_B64
        with self.assertRaisesRegex(ValueError,'remaining_media'):
            self.queue()

    def test_403_review_retains_budget_and_excludes_unanswered_turn(self):
        from relay import media_history
        base = self.raw()+b'\n'
        self.enterContext(patch.object(retention,'history',return_value=(self.path,base)))
        self.queue()
        self.assertEqual(self.db.claim(), self.key)
        sid = self.db.ledger.current_session(*self.key)['session_id']
        def guest(db, key, cfg, secret, work, gate_dir, prompt):
            db.ledger.update_session(sid, thread_id=self.thread)
            db.ledger.add_event(sid,'thread',outcome='resumed')
            db.reserve(key, 2, 79)
            fields = dict(provider='text',phase='programming',model=cfg['model'],transport_phase='verify')
            rid = db.ledger.begin_request(sid,turn_id='denied',meta=fields)
            self.error = db.ledger.record_error(sid,rid,stage='upstream',code='http_403')
            db.ledger.finish_request(rid,sent=1,delivered=0,local_status=403,upstream_status=403,
                                     terminal='error',error_id=self.error)
            db.ledger.add_event(sid,'thread',outcome='exited',meta={'exit':0})
            return 'blocked','upstream_error'
        result = engine.execute(self.db,self.key,self.cfg,'fixture',run=guest)
        self.db.finish(self.key,*result)
        clean = media_history.sanitized(base,turn_id='turn')
        rows = [dict(type='event_msg',payload=dict(type='task_started',turn_id='denied')),
                dict(type='response_item',payload=dict(type='message',role='user',content='prior feedback')),
                dict(type='event_msg',payload=dict(type='task_complete',turn_id='denied',error=dict(
                    codex_error_info=dict(http_connection_failed=dict(http_status_code=403)))))]
        def archive(*args):
            return self.path,clean+b''.join(json.dumps(r).encode()+b'\n' for r in rows)
        self.enterContext(patch.object(retention,'history',side_effect=archive))
        before = self.db.ledger.requests(sid)
        last_feedback = self.item['feedback']
        self.item = dict(session_id=sid,version=self.db.get(self.key)['version'],
                         feedback='Compare immutable buffer ownership after reset.',
                         recovery_digest=self.item['recovery_digest'],reviewed_denial=self.error)
        with self.assertRaisesRegex(ValueError,'unreviewed_denial'):
            self.queue()
        self.db.meta('reviewed:'+self.error,dict(scope='destination',error_id=self.error,
                                                code='http_403',review_after=1))
        for changes in [dict(delivered=1),dict(has_output=1),dict(upstream_status=401),dict(total_tokens=1)]:
            with patch.object(self.db.ledger,'requests',return_value=[dict(before[0],**changes)]):
                with self.assertRaises(ValueError):
                    self.queue()
        for change in [dict(feedback=last_feedback),dict(reviewed_denial='err_'+'a'*20),
                       dict(recovery_digest='0'*64)]:
            with self.assertRaises(ValueError):
                followup.enqueue(self.db,self.cfg,[dict(self.item,**change)])
        rows[1]['payload']['role']='assistant'
        with self.assertRaises(ValueError):
            self.queue()
        rows[1]['payload']['role']='user'
        self.assertEqual(self.queue()['queued'],['A'])
        self.assertEqual(self.db.claim(),self.key)
        fresh = self.db.ledger.current_session(*self.key)
        cfg,prompt=followup.pickup(self.db,self.key,fresh,self.cfg)
        self.assertEqual(cfg['resume']['thread_id'],self.thread)
        self.assertEqual(cfg['stop_at'],78)
        self.assertEqual(allocation.programming_calls(self.db.ledger.session(sid),before),1)
        self.assertEqual(self.db.ledger.requests(sid),before)
        home=self.root/'relay-session-abc/home/.codex'
        home.mkdir(parents=True)
        followup.restore(self.db,self.root,cfg['resume'])
        self.assertEqual((home/self.path).read_bytes(),clean)
        self.assertIn(self.item['feedback'],prompt)
