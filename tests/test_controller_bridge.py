"""Offline end-to-end tests of controller monitoring and reporting."""
import io
import json
import unittest
from unittest.mock import patch

from relay import cli, coordination, controller_stats, dashboard
from tests.test_core import Fixture, task


class ControllerBridge(Fixture):
    def setUp(self):
        super().setUp()
        self.run_id = self.submit(task())
        self.key = self.db.claim()

    def invoke(self, method, **fields):
        args = dict(run=self.run_id, **fields)
        m = dict(id=1, method='tools/call', params=dict(name=method, arguments=args))
        reply = cli.response(self.db, m)['result']
        self.assertFalse(reply['isError'], reply['content'])
        return json.loads(reply['content'][0]['text'])

    def test_progress_then_new_evidence(self):
        first = self.invoke('wait_event', seconds=0)
        self.assertEqual(first['reason'], 'snapshot')
        self.db.reserve(self.key, 1, 80)
        self.db.change(self.key, tools=2, tokens=27)
        again = self.invoke('wait_event', cursor=first['cursor'], seconds=0)
        self.assertEqual(again['reason'], 'timeout')
        proof = coordination.evidence(task(), ['a.py'], 'hidden detail', 0)
        stage = coordination.open_review(self.db, self.key, 'review', proof, 'private question')
        result = self.invoke('monitor', cursor=first['cursor'], seconds=2)
        self.assertEqual(result['reason'], 'action')
        self.assertEqual(result['reviews'][0]['task'], 'A')
        self.assertEqual(result['reviews'][0]['stage_id'], stage['stage_id'])
        self.assertNotIn('hidden detail', json.dumps(result))
        self.assertNotIn('private question', json.dumps(result))
        self.assertEqual(coordination.get_stage(self.db, stage['stage_id'])['status'], 'pending')
        self.assertLess(len(json.dumps(result)), 2048)

    def test_pause_retry_and_integration_signals(self):
        self.db.finish(self.key, 'blocked', 'http_503', interruption={'limit': 0})
        result = self.invoke('monitor', seconds=2)
        self.assertEqual(result['reason'], 'action')
        self.assertEqual(result['interruptions'][0]['state'], 'paused')
        self.assertEqual(result['interruptions'][0]['limit'], 0)
        self.assertEqual(result['interruptions'][0]['name'], 'A')

    def test_integration_not_just_done(self):
        self.db.finish(self.key, 'done', 'verified')
        before = self.invoke('wait_event', seconds=0)
        (self.db.root / self.run_id / 'integration.json').write_text('{"state":"verified"}')
        result = self.invoke('monitor', seconds=2, cursor=before['cursor'])
        self.assertEqual(result['reason'], 'integration')
        self.assertEqual(result['integration']['state'], 'verified')

    def test_usage_import_is_numeric_only(self):
        row = dict(response_id='sample-id', kind='monitor', input_tokens=91,
                   cached_input_tokens=63, cache_write_input_tokens=23, output_tokens=14)
        values = [row, row, dict(row, response_id='other', kind='mixed')]
        def ingest(data):
            return controller_stats.ingest(self.db, self.run_id, io.StringIO('\n'.join(map(json.dumps, data))))
        self.assertIsNone(dashboard._controller_view(self.db.root)['monitor'])
        for _ in range(2):
            self.assertEqual(ingest(values)['duplicates'], 1)
        snap = dashboard._controller_view(self.db.root)['monitor']
        self.assertEqual((snap['requests'], snap['input_tokens'], snap['output_tokens']), (1, 91, 14))
        with self.db.tx() as sql:
            self.assertNotIn('sample-id', sql.execute('SELECT summary FROM controller_usage').fetchone()[0])
        for bad in (dict(row, body='not accepted'), dict(row, output_tokens=-5), dict(row, cached_input_tokens=95)):
            with self.assertRaises(ValueError):
                ingest([row, bad])
        self.assertEqual(dashboard._controller_view(self.db.root)['monitor'], snap)

    def test_invalid_parameters(self):
        for op, arg in [('monitor', 0), ('monitor', 41), ('wait_event', True), ('wait_event', -1)]:
            with self.assertRaisesRegex(ValueError, 'invalid_arguments'):
                cli.dispatch(self.db, op, dict(run=self.run_id, seconds=arg))

    def test_versioned_recovery_does_not_steal_an_active_lease(self):
        stage = coordination.open_review(self.db, self.key, 'review', {'summary': 'example'})
        review = stage['stage_id']
        first, peer = 'r' * 20, 's' * 20
        claimed = self.invoke('review_claim', owner=first)
        self.assertNotIn(first, json.dumps(claimed))
        renewed = self.invoke('review_claim', owner=first, review=review, version=claimed['version'])
        args = dict(review=review, owner=peer, version=renewed['version'])
        with self.assertRaisesRegex(ValueError, 'review_owned'):
            cli.dispatch(self.db, 'review_claim', args)
        with self.assertRaisesRegex(ValueError, 'review_owned'):
            coordination.answer_stage(self.db, review, args['version'], 'proceed')
        with patch('relay.coordination._now', return_value=renewed['lease_until']):
            taken = cli.dispatch(self.db, 'review_claim', args)
            with self.assertRaisesRegex(ValueError, 'stale_version'):
                cli.dispatch(self.db, 'review_claim', args)
            with self.assertRaisesRegex(ValueError, 'review_owned'):
                coordination.answer_stage(self.db, review, taken['version'], 'proceed', owner=first)
            reply = dict(review=review, owner=peer, version=taken['version'], text='proceed')
            self.assertEqual(cli.dispatch(self.db, 'review_answer', reply)['status'], 'answered')
            self.assertTrue(cli.dispatch(self.db, 'review_answer', reply)['duplicate'])

    def test_json_resume_and_cancelled_peer(self):
        self.db.finish(self.key, 'blocked', 'upstream_error')
        first = self.invoke('monitor', seconds=1)
        self.assertEqual(first['jobs'][0]['state'], 'blocked')
        resume = json.dumps(first['resume'])
        again = self.invoke('monitor', cursor=resume, seconds=1)
        self.assertEqual((again['jobs'],again['reason']), ([], 'heartbeat'))
        self.assertEqual(cli.status(self.db, self.run_id)['integration_state'], 'unavailable')
        foreign = self.invoke('monitor', cursor=json.dumps(dict(first['resume'], run='other')), seconds=1)
        self.assertEqual(foreign['code'], 'wrong_run')
