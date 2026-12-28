"""Unit tests for the T05 main-controller review queue (offline, synthetic data)."""
from unittest.mock import patch
import json
import threading
import time
import unittest

from relay import cli, coordination
from tests.test_core import Fixture, task


class CoordinationCase(Fixture):
    def claimed(self):
        rid = self.submit()
        key = self.db.claim()
        sid = self.db.ledger.current_session(*key)['session_id']
        return rid, key, sid

    def test_evidence_and_version(self):
        spec = task()
        ev = coordination.evidence(spec, ['a.py'], 'changed value', 0,
                                   {'added': 1, 'removed': 1}, ['change'])
        self.assertEqual(ev['goal'], 'change a value')
        self.assertEqual(ev['files'], ['a.py'])
        self.assertEqual(ev['verify_exit'], 0)
        self.assertEqual(len(coordination.evidence_version(ev)), 24)
        changed = dict(ev, verify_exit=1)
        self.assertNotEqual(coordination.evidence_version(ev),
                            coordination.evidence_version(changed))
        self.assertEqual(coordination.evidence_version(ev),
                         coordination.evidence_version(dict(ev)))

    def test_dispatch_recording_is_idempotent(self):
        rid, key, sid = self.claimed()
        spec = self.spec()['tasks'][0]
        first = coordination.record_dispatch(self.db, key, spec, 'initial prompt')
        again = coordination.record_dispatch(self.db, key, spec, 'different prompt')
        self.assertEqual(first['stage_id'], again['stage_id'])
        stages = coordination.list_stages(self.db, session_id=sid)
        self.assertEqual(len(stages), 1)
        self.assertEqual(stages[0]['stage'], 'dispatch')
        message = coordination.get_message(self.db, first['stage_id'])
        self.assertEqual(message['state'], 'generated')
        self.assertEqual(message['body'], '')
        self.assertEqual(len(message['body_sha256']), 64)
        coordination.mark_sent(self.db, first['stage_id'], 'thread-1')
        self.assertEqual(coordination.get_stage(self.db, first['stage_id'])['status'], 'sent')
        coordination.mark_delivered(self.db, first['stage_id'])
        self.assertEqual(coordination.get_stage(self.db, first['stage_id'])['status'],
                         'delivered')
        self.assertEqual(coordination.get_message(self.db, first['stage_id'])['state'],
                         'delivered')
        summary = coordination.summary(self.db, rid)
        self.assertEqual(summary['sessions'], 1)
        self.assertEqual(summary['auto_interventions'], 1)
        self.assertEqual(summary['auto_expected'], 2)
        self.assertEqual(summary['human_replies'], 0)

    def test_review_claim_answer_and_replay(self):
        rid, key, sid = self.claimed()
        ev = coordination.evidence(task(), ['a.py'], 'report text', 0, {'added': 1})
        row = coordination.open_review(self.db, key, 'review', ev, 'please review this change')
        self.assertEqual(row['status'], 'pending')
        self.assertEqual(coordination.open_review(self.db, key, 'review', ev)['stage_id'],
                         row['stage_id'])
        self.assertEqual(coordination.wait_for_answer(self.db, row['stage_id'], 0.01)['status'],
                         'timeout')
        claimed = coordination.claim_stage(self.db, row['stage_id'])
        self.assertEqual(claimed['status'], 'claimed')
        version = claimed['version']
        with self.assertRaises(ValueError):
            coordination.answer_stage(self.db, row['stage_id'], version + 1, 'stale')
        with self.assertRaises(ValueError):
            coordination.answer_stage(self.db, row['stage_id'], version, '')
        answered = coordination.answer_stage(self.db, row['stage_id'], version,
                                              'Please fix the boundary condition.')
        self.assertEqual(answered['status'], 'answered')
        self.assertEqual(answered['answer'], 'Please fix the boundary condition.')
        self.assertEqual(answered['answer_actor'], 'main_codex')
        waited = coordination.wait_for_answer(self.db, row['stage_id'], 0.1)
        self.assertEqual(waited['status'], 'answered')
        self.assertEqual(waited['text'], 'Please fix the boundary condition.')
        replay = coordination.answer_stage(self.db, row['stage_id'], answered['version'],
                                           'Please fix the boundary condition.')
        self.assertTrue(replay.get('duplicate'))
        with self.assertRaises(ValueError):
            coordination.answer_stage(self.db, row['stage_id'], answered['version'], 'other text')
        coordination.mark_sent(self.db, row['stage_id'], 'thread-x')
        self.assertEqual(coordination.get_stage(self.db, row['stage_id'])['status'], 'sent')
        coordination.mark_delivered(self.db, row['stage_id'])
        self.assertEqual(coordination.get_stage(self.db, row['stage_id'])['status'],
                         'delivered')
        kinds = [e['kind'] for e in self.db.ledger.events(sid, limit=200)]
        self.assertIn('stage_feedback', kinds)
        self.assertIn('note', kinds)

    def test_claim_oldest_and_summary(self):
        rid, key, sid = self.claimed()
        for i in range(2):
            ev = coordination.evidence(task(), ['a.py'], 'report %d' % i, 0)
            coordination.open_review(self.db, key, 'review', ev, 'question %d' % i)
        first = coordination.claim_stage(self.db)
        second = coordination.claim_stage(self.db)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertNotEqual(first['stage_id'], second['stage_id'])
        self.assertIsNone(coordination.claim_stage(self.db))
        summary = coordination.summary(self.db, rid)
        self.assertEqual(summary['stages']['review']['total'], 2)

    def test_dispatch_is_not_a_review(self):
        rid, key, sid = self.claimed()
        stage = coordination.record_dispatch(self.db, key, self.spec()['tasks'][0], 'prompt')
        with self.assertRaises(ValueError):
            coordination.answer_stage(self.db, stage['stage_id'], 0, 'not allowed')
        self.assertIsNone(coordination.claim_stage(self.db))

    def test_cancelled_session_cannot_be_answered(self):
        rid, key, sid = self.claimed()
        ev = coordination.evidence(task(), ['a.py'], 'report', 0)
        row = coordination.open_review(self.db, key, 'review', ev)
        self.db.cancel(rid)
        with self.assertRaises(ValueError):
            coordination.answer_stage(self.db, row['stage_id'], row['version'], 'go on')

    def test_terminal_session_and_wrong_thread(self):
        rid, key, sid = self.claimed()
        ev = coordination.evidence(task(), ['a.py'], 'report', 0)
        row = coordination.open_review(self.db, key, 'review', ev)
        self.db.ledger.update_session(sid, thread_id='thread-a')
        with self.assertRaises(ValueError):
            coordination.answer_stage(self.db, row['stage_id'], row['version'], 'go on',
                                      thread_id='thread-b')
        self.db.finish(key, 'done', 'verified')
        with self.assertRaises(ValueError):
            coordination.answer_stage(self.db, row['stage_id'], row['version'], 'go on',
                                      thread_id='thread-a')

    def test_concurrent_recovery_wait(self):
        rid, key, sid = self.claimed()
        ev = coordination.evidence(task(), ['a.py'], 'report', 0)
        row = coordination.open_review(self.db, key, 'review', ev)
        box = {}

        def waiter():
            box['result'] = coordination.wait_for_answer(self.db, row['stage_id'], 5)

        thread = threading.Thread(target=waiter)
        thread.start()
        time.sleep(0.05)
        claimed = coordination.claim_stage(self.db, row['stage_id'])
        coordination.answer_stage(self.db, row['stage_id'], claimed['version'], 'go on')
        thread.join(5)
        self.assertEqual(box['result']['status'], 'answered')
        self.assertEqual(box['result']['text'], 'go on')

    def test_successor_is_unique(self):
        self.assertEqual(coordination.bind_successor(self.db, 's1', 's2')['successor_session_id'],
                         's2')
        self.assertEqual(coordination.bind_successor(self.db, 's1', 's2')['successor_session_id'],
                         's2')
        with self.assertRaises(ValueError):
            coordination.bind_successor(self.db, 's1', 's3')
        self.assertEqual(len(coordination.successors(self.db, 's1')), 1)

    def test_snapshots_and_html(self):
        rid, key, sid = self.claimed()
        snap = coordination.record_checkpoint(self.db, key,
                                               dict(calls=60, tokens=10, tools=2))
        self.assertEqual(snap['kind'], 'checkpoint')
        self.assertEqual(snap['payload']['calls'], 60)
        latest = coordination.latest_snapshot(self.db, sid, ['checkpoint'])
        self.assertEqual(latest['snapshot_id'], snap['snapshot_id'])
        self.assertIsNone(coordination.latest_snapshot(self.db, sid, ['verified']))
        ev = coordination.evidence(task(), ['a.py'], 'report <safe>', 0)
        row=coordination.open_review(self.db, key, 'review', ev, 'please <review>')
        page = coordination.review_page(self.db, rid)
        self.assertIn('Relay 主控复核状态', page)
        self.assertIn(row['evidence_version'][:12], page)
        self.assertIn('&lt;review&gt;', page)
        self.assertNotIn('<review>', page)

    def test_mcp_review_tools(self):
        rid, key, sid = self.claimed()
        coordination.record_dispatch(self.db, key, self.spec()['tasks'][0], 'initial prompt')
        names = {t['name'] for t in cli.response(
            self.db, dict(id=1, method='tools/list'))['result']['tools']}
        self.assertTrue({'reviews', 'review_claim', 'review_answer'} <= names)
        listed = cli.response(self.db, dict(id=2, method='tools/call', params=dict(
            name='reviews', arguments=dict(run=rid))))
        self.assertFalse(listed['result']['isError'])
        payload = json.loads(listed['result']['content'][0]['text'])
        self.assertEqual(payload['summary']['sessions'], 1)
        ev = coordination.evidence(task(), ['a.py'], 'report', 0)
        row = coordination.open_review(self.db, key, 'review', ev, 'need answer')
        claimed = cli.response(self.db, dict(id=3, method='tools/call', params=dict(
            name='review_claim', arguments=dict(run=rid))))
        claim_payload = json.loads(claimed['result']['content'][0]['text'])
        self.assertEqual(claim_payload['stage_id'], row['stage_id'])
        answer = cli.response(self.db, dict(id=4, method='tools/call', params=dict(
            name='review_answer', arguments=dict(review=row['stage_id'],
                                                 version=claim_payload['version'],
                                                 text='continue with test fix'))))
        self.assertFalse(answer['result']['isError'])
        self.assertEqual(json.loads(answer['result']['content'][0]['text'])['status'],
                         'answered')
        html = cli.response(self.db, dict(id=5, method='tools/call', params=dict(
            name='reviews', arguments=dict(run=rid, html=True))))
        html_payload = json.loads(html['result']['content'][0]['text'])
        self.assertIn('Relay 主控复核状态', html_payload['html'])


if __name__ == '__main__':
    unittest.main()
