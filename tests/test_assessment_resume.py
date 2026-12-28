"""Resume a refused first check only from a reviewed, unchanged original task."""
import hashlib
import json
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from relay import assessment, cli, container, coordination, engine, followup, guard, retention, route
from tests.test_core import Fixture, seed, task
from tests.test_handoff import events_for_report, fake_proc


class CheckRecovery(Fixture):
    def setUp(self):
        super().setUp()
        self.cfg.update(ability_check=True, auto_start=True, reasoning_effort='max')
        args = dict(self.spec(dict(task(), priority='important')), plan_id='example',
                    plan_version='1', source='plan')
        receipt = route.dispatch_plan(self.db, args, self.cfg, lambda _: None, seed)
        run = receipt['run']
        self.key = self.db.claim()
        self.folder = self.db.root / run / 'A'
        self.cfg.update(pin=dict(manifest_id='pin', codex_version='client'),
                        authorization=route.check_run(self.db, run, self.cfg))
        self.sid = self.db.ledger.current_session(*self.key)['session_id']
        self.thread = str(uuid4())
        self.db.ledger.update_session(self.sid, thread_id=self.thread)
        self.enterContext(patch.object(guard, 'pin', return_value=self.cfg))
        self.enterContext(patch.object(retention, 'public_status', return_value=dict(
            state='retained', has_history=True, expires_at=int(time.time())+600)))
        self.enterContext(patch.object(retention, '_lookup', return_value={'session_id': self.sid}))
        self.owner = self.enterContext(patch.object(retention, '_owned', return_value=dict(
            running=False, finished_at=1)))
        self.path = Path('sessions/2026/12/27/rollout-2026-12-27T01-02-03-'+self.thread+'.jsonl')
        self.history = [
            dict(type='session_meta', payload=dict(id=self.thread)),
            dict(type='response_item', payload=dict(type='message', role='user',
                 content=[dict(type='input_text', text=assessment.QUESTION)])),
        ]
        def replay(root, sid):
            return self.path, b'\n'.join(json.dumps(item).encode() for item in self.history)
        self.enterContext(patch.object(retention, 'history', side_effect=replay))
        coordination.ensure(self.db)
        def refused(db, key, cfg, secret, work, gate_dir, prompt, review, assign):
            self.assertIsNotNone(assign)
            self.assertFalse(coordination.list_stages(db, session_id=self.sid))
            db.reserve(key, 1, 80)
            self.fields = dict(provider='text', phase='assessment', transport_phase='verify', model=cfg['model'])
            self.rid = db.ledger.begin_request(self.sid, turn_id='turn-1', meta=self.fields)
            eid = db.ledger.record_error(self.sid, self.rid, stage='upstream', code='http_400')
            db.ledger.finish_request(self.rid, sent=1, terminal='error', delivered=0,
                                     upstream_status=400, local_status=400, error_id=eid)
            db.ledger.add_event(self.sid, 'thread', outcome='exited', meta={'exit': 0})
            return 'blocked', 'upstream_error'
        with patch.object(container, 'run', side_effect=refused):
            result = engine.execute(self.db, self.key, self.cfg, 'fixture')
        self.db.finish(self.key, *result)
        self.item = dict(session_id=self.sid, version=self.db.get(self.key)['version'],
                         recovery_digest=hashlib.sha256(b'').hexdigest(), resume_assessment=True)

    def enqueue(self, **overrides):
        return followup.enqueue(self.db, self.cfg, [dict(self.item, **overrides)])

    def test_scoped_recovery_uses_same_thread_and_dispatches_only_after_the_grade(self):
        before = self.db.ledger.requests(self.sid)
        self.assertEqual(self.enqueue()['queued'], ['A'])
        with self.assertRaisesRegex(ValueError, 'stale_followup'):
            self.enqueue()
        self.assertEqual(self.db.claim(), self.key)
        new = self.db.ledger.current_session(*self.key)['session_id']
        def resumed(db, key, cfg, secret, work, gate_dir, prompt, review, assign):
            self.assertIn('change a value', prompt)
            self.assertNotIn('Read HANDOFF.md', prompt)
            self.assertEqual((cfg['handoff_at'], cfg['stop_at']), (77, 79))
            self.assertEqual(cfg['resume']['thread_id'], self.thread)
            self.assertIsNone(coordination.stage_for_session(db, new, 'dispatch'))
            for phase in ('assessment', 'programming'):
                db.reserve(key, 2, 79)
                rid = db.ledger.begin_request(new, meta=dict(provider='text', phase=phase))
                db.ledger.finish_request(rid, sent=1, delivered=1, local_status=200, upstream_status=200,
                                         usage=dict(input_tokens=5, output_tokens=1, total_tokens=6))
            path = '/relay-state/relay-session-demo/home/.codex/'+str(self.path)
            messages = events_for_report()
            messages[1]['result']['thread'] = dict(id=self.thread, ephemeral=False, turns=[{}], path=path)
            messages[2:2] = [dict(id=3, result=dict(turn=dict(id='answer'))),
                             dict(method='item/completed', params=dict(item=dict(type='agentMessage', text='21'))),
                             dict(method='turn/completed', params=dict(turn=dict(status='completed')))]
            proc = fake_proc(messages)
            gate = SimpleNamespace(stop=None, warning=False, live=None)
            with patch.object(followup, 'restore', return_value=path):
                result = container.dialog(proc, db, key, cfg, gate, prompt, time.monotonic()+10,
                    review=lambda _: dict(text='Verify edge cases.'), assign=assign)
            sent = [json.loads(line) for line in proc.stdin.getvalue().splitlines()]
            self.assertEqual([x['method'] for x in sent[:3]], ['initialize','initialized','thread/resume'])
            turns = [x['params']['input'][0]['text'] for x in sent if x['method']=='turn/start']
            self.assertEqual(turns, [assessment.RESUME_QUESTION, prompt, 'Verify edge cases.'])
            (work/'a.py').write_text('x = 2\n')
            return result
        with patch.object(container, 'run', side_effect=resumed):
            result = engine.execute(self.db, self.key, self.cfg, 'fixture', verify=lambda *_: 0)
        self.assertEqual(result, ('done', 'verified'))
        self.db.finish(self.key, *result)
        self.assertEqual(self.db.ledger.requests(self.sid), before)
        job = cli.status(self.db, self.key[0])['jobs'][0]
        self.assertEqual(job['thread_calls'], 3)
        self.assertEqual(job['assessment'], dict(grade='correct', priority='important',
                                               effort='max', programming_calls=1))
        self.assertEqual(followup._counter(self.db, self.db.ledger.session(new), self.cfg), 3)

    def test_no_generic_replay_or_arbitrary_instruction(self):
        for data in (dict(feedback='replace the task'), dict(recovery_digest='0'*64),
                     dict(resume_assessment=False), dict(version=0)):
            with self.assertRaises(ValueError):
                self.enqueue(**data)
        item = dict(self.item, feedback='change the plan')
        del item['resume_assessment']
        with self.assertRaises(ValueError):
            followup.enqueue(self.db, self.cfg, [item])
        self.cfg['ability_check'] = False
        with self.assertRaisesRegex(ValueError, 'invalid_assessment_recovery'):
            self.enqueue()
        self.assertEqual(self.db.get(self.key)['state'], 'blocked')

    def test_never_replay_an_answer_or_different_phase(self):
        original = self.db.ledger.request(self.rid)
        for field, value in (('upstream_status',200), ('upstream_status',403), ('has_output',1),
                             ('sent',0), ('delivered',1), ('usage_verified',1), ('total_tokens',5),
                             ('terminal','timeout'), ('response_id','response'), ('error_id',None),
                             ('meta',dict(self.fields, phase='programming'))):
            self.db.ledger.mark_request(self.rid, **{field:value})
            with self.assertRaisesRegex(ValueError, 'incomplete_prior_session'):
                self.enqueue()
            self.db.ledger.mark_request(self.rid, **{field:self.fields if field=='meta' else original[field]})
        self.db.ledger.add_event(self.sid, 'tool_call', actor='child')
        with self.assertRaisesRegex(ValueError, 'incomplete_prior_session'):
            self.enqueue()

    def test_no_recovery_from_live_or_changed_workspace(self):
        self.owner.return_value.update(running=True)
        with self.assertRaisesRegex(ValueError, 'history_unavailable'):
            self.enqueue()
        self.owner.return_value.update(running=False)
        (self.folder/'s1/work/a.py').write_text('x = 17\n')
        with self.assertRaisesRegex(ValueError, 'artifact_changed'):
            self.enqueue()

    def test_unrelated_or_answered_history_is_not_an_initial_check(self):
        question = self.history.pop()
        with self.assertRaisesRegex(ValueError, 'incomplete_prior_session'):
            self.enqueue()
        self.history.extend([question, dict(type='response_item',payload=dict(
            type='message', role='assistant', content=[]))])
        with self.assertRaisesRegex(ValueError, 'incomplete_prior_session'):
            self.enqueue()

    def test_pickup_rechecks_retained_history_after_queuing(self):
        self.enqueue()
        self.db.claim()
        self.history.append(dict(type='event_msg', payload=dict(type='other')))
        with self.assertRaisesRegex(ValueError, 'followup_changed'):
            followup.pickup(self.db, self.key, self.db.ledger.current_session(*self.key), self.cfg)
