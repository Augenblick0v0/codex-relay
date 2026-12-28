"""T05 integration tests: review feedback, review loop limits and handoff evidence."""
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path
import io
import json
import time
import unittest

from relay import container, coordination, engine
from tests.test_core import Fixture, task


def events_for_report():
    return [
        dict(id=1, result={}),
        dict(id=2, result={'thread': {'id': 'thread-r5'}}),
        dict(id=3, result={'turn': {'id': 'turn-1'}}),
        dict(method='item/completed', params={'item': {'type': 'commandExecution'}}),
        dict(method='item/completed', params={'item': {'type': 'agentMessage',
                                                        'text': 'REPORT changed a.py; tests run'}}),
        dict(method='turn/completed', params={'turn': {'status': 'completed'}}),
        dict(id=3, result={'turn': {'id': 'turn-2'}}),
        dict(method='item/completed', params={'item': {'type': 'commandExecution'}}),
        dict(method='item/completed', params={'item': {'type': 'agentMessage',
                                                        'text': 'DONE reviewed change'}}),
        dict(method='turn/completed', params={'turn': {'status': 'completed'}}),
    ]


def fake_proc(events):
    return SimpleNamespace(stdin=io.BytesIO(), stdout=io.BytesIO(b''.join(
        (json.dumps(e) + '\n').encode() for e in events)))


class HandoffCase(Fixture):
    def claimed(self):
        rid = self.submit()
        key = self.db.claim()
        sid = self.db.ledger.current_session(*key)['session_id']
        return rid, key, sid

    def auto_answer(self):
        original = coordination.wait_for_answer

        def wait(db, stage_id, timeout, abort=None, poll=0.05):
            row = coordination.get_stage(db, stage_id)
            if row is not None and row['status'] == 'pending':
                claimed = coordination.claim_stage(db, stage_id)
                coordination.answer_stage(db, stage_id, claimed['version'],
                                          'Please continue with the reviewed change.')
            return original(db, stage_id, timeout, abort, poll)
        return wait

    def test_dialog_report_gets_main_codex_review(self):
        rid, key, sid = self.claimed()
        self.db.reserve(key, 1, 80)
        spec = self.spec()['tasks'][0]
        coordination.record_dispatch(self.db, key, spec, 'initial prompt')
        calls = []

        def review(text):
            self.assertIn('changed a.py', text)
            ev = coordination.evidence(spec, ['a.py'], text, 0, {'added': 1})
            row = coordination.open_review(self.db, key, 'review', ev, 'review this diff')
            claimed = coordination.claim_stage(self.db, row['stage_id'])
            coordination.answer_stage(self.db, row['stage_id'], claimed['version'],
                                      'Continue with the verified change.')
            calls.append(row['stage_id'])
            return {'text': 'Continue with the verified change.', 'stage_id': row['stage_id']}

        proc = fake_proc(events_for_report())
        gate = SimpleNamespace(stop=None, warning=False)
        result = container.dialog(proc, self.db, key, self.cfg, gate, 'initial prompt',
                                  time.monotonic() + 10, review=review)
        self.assertEqual(result, ('done', 'DONE reviewed change'))
        self.assertEqual(len(calls), 1)
        stages = coordination.list_stages(self.db, session_id=sid)
        by_stage = {row['stage']: row for row in stages}
        self.assertEqual(by_stage['dispatch']['status'], 'delivered')
        self.assertEqual(by_stage['review']['status'], 'delivered')
        summary = coordination.summary(self.db, rid)
        self.assertEqual(summary['auto_interventions'], 2)
        self.assertEqual(summary['auto_expected'], 2)
        self.assertEqual(summary['human_replies'], 0)

    def test_last_call_keeps_the_completed_handoff_and_stops_without_successor(self):
        from relay import cli
        rid = self.submit(task('A'), task('B', 'b.py', ['A']))
        key = self.db.claim()
        self.cfg.update(handoff_at=1, stop_at=2, max_sessions=1)
        sid = self.db.ledger.current_session(*key)['session_id']
        summary = 'HANDOFF parser tested, exporter remains'
        for _ in range(2):
            self.db.reserve(key, 1, 2)
            request = self.db.ledger.begin_request(sid)
            self.db.ledger.mark_request(request, sent=1)
            self.db.ledger.finish_request(request, terminal='complete', delivered=1,
                usage=dict(input_tokens=100, output_tokens=12, total_tokens=112),
                upstream_status=200, local_status=200)

        def capped(db, k, cfg, secret, work, gate_dir, prompt, review=None):
            (work / 'a.py').write_text('x = 2\n')
            events = events_for_report()[:6]
            events[4]['params']['item']['text'] = summary
            gate = SimpleNamespace(stop='budget_limit', warning=True)
            return container.dialog(fake_proc(events), db, k, cfg, gate, prompt,
                                    time.monotonic() + 10, review=review)

        with patch.object(engine.container, 'run', capped), patch.object(engine.diagnostics, 'incident') as incident:
            engine.job(self.db, key, self.cfg, 'synthetic')
        job = self.db.get(key)
        self.assertEqual((job['state'], job['reason']), ('stopped', 'call_limit_reached'))
        incident.assert_not_called()
        self.assertIsNone(self.db.claim())
        self.assertEqual(self.db.get((rid, 'B'))['reason'], 'dependency')
        jobs = cli.dispatch(self.db, 'collect', {'run': rid})['jobs']
        first = next(j for j in jobs if j['name'] == 'A')
        self.assertNotIn('patch', first)
        self.assertIn(summary, Path(first['handoff']).read_text())
        self.assertIn('+x = 2', Path(first['candidate']).read_text())
        self.assertFalse(coordination.successors(self.db, sid))

    def test_failed_last_turn_cannot_claim_clean_stop(self):
        rid, key, sid = self.claimed()
        self.db.reserve(key, 1, 1)
        events = events_for_report()[:6]
        events[4]['params']['item']['text'] = 'HANDOFF stale interim report'
        events[5]['params']['turn']['status'] = 'failed'
        gate = SimpleNamespace(stop='budget_limit', warning=True)
        self.assertEqual(container.dialog(fake_proc(events), self.db, key, self.cfg, gate,
                                         'initial', time.monotonic() + 10), ('handoff', 'budget_limit'))

    def test_engine_review_cycle_and_evidence_snapshot(self):
        rid, key, sid = self.claimed()
        self.db.reserve(key, 1, 80)

        def fake_run(db, key, cfg, secret, work, gate_dir, prompt, review=None):
            (work / 'a.py').write_text('x = 2\n')
            proc = fake_proc(events_for_report())
            gate = SimpleNamespace(stop=None, warning=False)
            return container.dialog(proc, db, key, cfg, gate, prompt,
                                    time.monotonic() + 10, review=review)

        with patch.object(engine.container, 'run', fake_run), \
                patch.object(coordination, 'wait_for_answer', self.auto_answer()):
            state, why = engine.execute(self.db, key, self.cfg, 'synthetic', verify=lambda *_: 0)
        self.assertEqual((state, why), ('done', 'verified'))
        latest = coordination.latest_snapshot(self.db, sid, ['verified'])
        self.assertIsNotNone(latest)
        self.assertEqual(latest['payload']['verify_exit'], 0)
        self.assertEqual(latest['payload']['files'], ['a.py'])
        stage = coordination.latest_review(self.db, sid)
        self.assertIsNotNone(stage)
        self.assertEqual(stage['stage'], 'review')
        self.assertEqual(stage['status'], 'delivered')
        self.assertTrue(stage['question'].startswith('Review review evidence_version='))
        self.assertIn('diff=', stage['question'])

    def test_review_timeout_blocks_without_resend(self):
        rid, key, sid = self.claimed()

        def fake_run(db, key, cfg, secret, work, gate_dir, prompt, review=None):
            (work / 'a.py').write_text('x = 5\n')
            verdict = review('stage report')
            if verdict.get('blocked'):
                return 'blocked', verdict['blocked']
            return 'done', 'DONE'

        with patch.object(engine.container, 'run', fake_run), \
                patch.object(coordination, 'wait_for_answer',
                             return_value={'status': 'timeout', 'text': ''}):
            state, why = engine.execute(self.db, key, self.cfg, 'synthetic', verify=lambda *_: 0)
        self.assertEqual((state, why), ('blocked', 'review_timeout'))
        self.assertEqual(coordination.latest_snapshot(self.db, sid)['kind'],
                         'awaiting_review')

    def test_same_evidence_does_not_loop(self):
        rid, key, sid = self.claimed()

        def fake_run(db, key, cfg, secret, work, gate_dir, prompt, review=None):
            for i in range(2):
                (work / 'a.py').write_text('x = 2\n')
                verdict = review('same report')
                if verdict.get('blocked'):
                    return 'blocked', verdict['blocked']
            return 'done', 'DONE'

        with patch.object(engine.container, 'run', fake_run), \
                patch.object(coordination, 'wait_for_answer', self.auto_answer()):
            state, why = engine.execute(self.db, key, self.cfg, 'synthetic', verify=lambda *_: 0)
        self.assertEqual((state, why), ('blocked', 'same_evidence_no_progress'))
        reviews = [s for s in coordination.list_stages(self.db, session_id=sid)
                   if s['stage'] == 'review']
        self.assertEqual(len(reviews), 1)

    def test_correction_loop_limit(self):
        rid, key, sid = self.claimed()

        def fake_run(db, key, cfg, secret, work, gate_dir, prompt, review=None):
            for i in range(4):
                (work / 'a.py').write_text('x = %d\n' % (10 + i))
                verdict = review('report %d' % i)
                if verdict.get('blocked'):
                    return 'blocked', verdict['blocked']
            return 'done', 'DONE'

        with patch.object(engine.container, 'run', fake_run), \
                patch.object(coordination, 'wait_for_answer', self.auto_answer()):
            state, why = engine.execute(self.db, key, self.cfg, 'synthetic', verify=lambda *_: 0)
        self.assertEqual((state, why), ('blocked', 'review_loop_limit'))
        corrections = [s for s in coordination.list_stages(self.db, session_id=sid)
                       if s['stage'] == 'correction']
        self.assertEqual(len(corrections), 2)

    def test_handoff_records_evidence_and_successor(self):
        rid = self.submit()
        key = self.db.claim()
        sid1 = self.db.ledger.current_session(*key)['session_id']

        def first(db, k, cfg, secret, work, gate, prompt):
            (work / 'a.py').write_text('x = 2\n')
            return 'handoff', 'review value'

        def second(db, k, cfg, secret, work, gate, prompt):
            (work / 'a.py').write_text('x = 3\n')
            return 'done', 'DONE updated value'

        state, why = engine.execute(self.db, key, self.cfg, 'synthetic', first, lambda *_: 0)
        self.assertEqual((state, why), ('queued', 'handoff'))
        self.db.finish(key, state, why)
        self.assertEqual(self.db.claim(), key)
        sid2 = self.db.ledger.current_session(*key)['session_id']
        handoff_text = (self.db.root / rid / 'A' / 's1' / 'HANDOFF.md').read_text()
        self.assertIn('Evidence version:', handoff_text)
        self.assertIn('Symbols:', handoff_text)
        state, why = engine.execute(self.db, key, self.cfg, 'synthetic', second, lambda *_: 0)
        self.assertEqual((state, why), ('done', 'verified'))
        self.assertEqual(len(coordination.successors(self.db, sid1)), 1)
        self.assertEqual(coordination.successors(self.db, sid1)[0]['successor_session_id'], sid2)
        kinds = {s['stage'] for s in coordination.list_stages(self.db, session_id=sid1)}
        self.assertIn('dispatch', kinds)


    def test_single_session_checkpoint_is_replayed_sealed_and_collectable(self):
        from relay import cli
        rid = self.submit(dict(task(), handoff_mode='manual'), task('B','b.py',['A']))
        key = self.db.claim()
        sid = self.db.ledger.current_session(*key)['session_id']
        self.db.reserve(key, 1, 80)
        req = self.db.ledger.begin_request(sid)
        self.db.ledger.mark_request(req, sent=1)
        self.db.ledger.finish_request(req, terminal='complete', delivered=1,
                usage=dict(input_tokens=100, output_tokens=12, total_tokens=112),
                upstream_status=200, local_status=200)
        report = ('HANDOFF\nGOAL: change the parser and test it\nCHANGES: a.py parse_number\n'
                  + 'more details ' * 230 + '\nCHECKS: python3 -m unittest, 3 OK\n'
                  'NEXT: add negative numbers to parse_number\nBOUNDARIES: avoid floats')
        def checkpoint(db, k, cfg, secret, work, gate_dir, prompt, review=None):
            (work / 'a.py').write_text('def parse_number(): return 7\n')
            events = events_for_report()[:6]
            events[4]['params']['item']['text'] = report
            return container.dialog(fake_proc(events), db, k, cfg,
                SimpleNamespace(stop=None, warning=True), prompt, time.monotonic()+10)
        def verify(k, candidate, command, image, cfg=None):
            self.assertEqual(candidate.name,'verify')
            self.assertIn('parse_number', (candidate/'a.py').read_text())
            self.assertFalse((candidate/'HANDOFF.md').exists())
            return 0
        with patch.object(engine.container,'run',checkpoint), patch.object(engine.container,'verify',verify):
            engine.job(self.db,key,self.cfg,'fixture')
        self.assertEqual(self.db.get(key)['state'],'handoff_ready')
        self.assertIsNone(self.db.claim())
        self.assertEqual(self.db.get((rid,'B'))['reason'],'dependency')
        entry = cli.dispatch(self.db,'collect',dict(run=rid))['jobs'][0]
        self.assertNotIn('patch',entry)
        self.assertEqual(entry['verify_exit'],0)
        note = Path(entry['handoff'])
        self.assertEqual(note.read_bytes(),(note.parent/'work'/'HANDOFF.md').read_bytes())
        text = note.read_text()
        self.assertEqual(text.count('## '),5)
        self.assertIn('a.py parse_number',text.split('## 2.')[1].split('## 3.')[0])
        self.assertIn('3 OK',text.split('## 3.')[1].split('## 4.')[0])
        self.assertIn('exit 0',text)
        self.assertIn('negative numbers',text.split('## 4.')[1].split('## 5.')[0])
        self.assertIn('avoid floats',text.split('## 5.')[1])
        self.assertFalse(coordination.successors(self.db,sid))
        self.assertIn(('handoff','handoff_ready'),[(x['kind'],x['outcome']) for x in self.db.ledger.events(sid)])
        note.write_text('modified')
        with self.assertRaisesRegex(ValueError,'artifact_changed'):
            cli.dispatch(self.db,'collect',dict(run=rid))

    def test_manual_handoff_requires_delivery_and_real_content(self):
        with self.assertRaisesRegex(ValueError,'bad_handoff_mode'):
            self.submit(dict(task(),handoff_mode='unexpected'))
        self.assertFalse(engine.handoff_parts('HANDOFF partial'))
        self.assertFalse(engine.handoff_parts('HANDOFF\nGOAL: x\nCHANGES: a\nCHECKS:\nNEXT: n\nBOUNDARIES: b'))
        self.submit(dict(task(),handoff_mode='manual'))
        key = self.db.claim()
        def no_delivery(db, k, cfg, secret, work, gate_dir, prompt):
            (work/'a.py').write_text('x = 4\n')
            return 'handoff','HANDOFF\nGOAL: x\nCHANGES: a\nCHECKS: ok\nNEXT: n\nBOUNDARIES: b'
        self.assertEqual(engine.execute(self.db,key,self.cfg,'fixture',no_delivery,lambda *_:0),
                         ('blocked','incomplete_handoff'))

    def test_failed_replay_overrides_model_claim_and_keeps_diagnostics(self):
        note=engine.handoff(task(),['a.py'],
            'HANDOFF\nGOAL: parser\nCHANGES: a.py\nCHECKS: unit passed\nNEXT: export\nBOUNDARIES: CPU',
            dict(payload=dict(verify_exit=1,verification_summary='AssertionError: value mismatch')))
        self.assertIn('FAILED (exit 1)',note)
        self.assertIn('AssertionError: value mismatch',note)
        self.assertIn('先复现并修复',note.split('## 4.')[1])

    def test_final_check_is_optional_and_last_reply_is_text_only(self):
        from relay import transport
        _,key,_=self.claimed()
        self.cfg.update(handoff_at=1,stop_at=3)
        received=[]
        def send(body, secret):
            received.append(json.loads(body))
            return 200,'application/json',json.dumps(dict(id='resp_test',status='completed',
                output=[dict(type='message',role='assistant',content=[dict(type='output_text',text='HANDOFF')])],
                usage=dict(input_tokens=10,output_tokens=3,total_tokens=13))).encode()
        gate=transport.Gate(self.db,key,self.cfg,'fixture',send)
        body=json.dumps(dict(model=self.cfg['model'],instructions='test',stream=True,
             input=[dict(type='message',role='user',content='change the parser')])).encode()
        for _ in range(3):
            self.assertEqual(gate.request(body)[0],200)
        self.assertNotIn('tool_choice',received[1])
        self.assertIn('single short final check',received[1]['input'][-1]['content'][0]['text'])
        self.assertEqual(received[2]['tool_choice'],'none')
        self.assertIn('No more tools',received[2]['input'][-1]['content'][0]['text'])
        self.assertEqual(gate.request(body)[0],400)
        self.assertEqual(len(received),3)


if __name__ == '__main__':
    unittest.main()
