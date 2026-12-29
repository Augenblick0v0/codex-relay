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

    def test_result_seal_and_integration_are_scanned_as_source(self):
        from relay import engine, guard
        def run(db, key, cfg, arg, work, gate, prompt):
            (work/'a.py').write_text('@example.decorator\ndef example(): pass\n')
            return 'done', 'updated example'
        def verify(*args):
            return 0
        state, reason = engine.execute(self.db, self.key, self.cfg, 'example', run, verify)
        self.assertEqual((state,reason), ('done','verified'))
        self.db.finish(self.key, state, reason)
        engine.integrate(self.db, self.run_id, self.cfg, verify)
        result = cli.dispatch(self.db, 'collect', dict(run=self.run_id))
        self.assertEqual(result['integration']['state'], 'verified')
        path = self.db.root / self.run_id / 'combined.patch'
        guard.check(self.db, path)
        path.write_text('changed')
        with self.assertRaisesRegex(ValueError, 'artifact_changed'):
            guard.check(self.db, path)

    def test_review_notification_survives_reconnect_and_progress(self):
        from relay.store import Store
        ev = coordination.evidence(task(), ['a.py'], 'example', 0)
        row = coordination.open_review(self.db, self.key, 'review', ev)
        first = self.invoke('monitor', seconds=1)
        coordination.claim_stage(self.db, row['stage_id'])
        self.db = Store(self.db.root)
        claimed = self.invoke('monitor', cursor=json.dumps(first['resume']), seconds=1)
        self.assertEqual(claimed['reviews'][0]['status'], 'claimed')
        self.db.reserve(self.key, 1, 78)
        self.assertEqual(self.invoke('monitor', cursor=json.dumps(claimed['resume']), seconds=1)['reason'], 'heartbeat')

    def test_old_wait_does_not_page_review_bodies(self):
        coordination.open_review(self.db, self.key, 'review', {'summary':'sample'})
        with patch.object(coordination, 'list_stages', side_effect=AssertionError), \
                patch.object(cli.time, 'sleep', side_effect=AssertionError):
            data = self.invoke('wait', seconds=1)
        self.assertEqual(data['coordination']['stages']['review']['pending'], 1)

    def test_old_snapshot_is_checked_before_child_start(self):
        from relay import engine
        (self.db.root / self.run_id / 'base' / 'a.py').write_text('label = "internal use only"')
        with patch.object(engine.container, 'run', side_effect=AssertionError):
            result = engine.execute(self.db, self.key, self.cfg, 'example')
        self.assertEqual(result, ('blocked', 'sensitive_artifact'))

    def test_snapshot_identity_is_scoped_to_the_session(self):
        second = self.submit(task())
        key = self.db.claim()
        self.assertEqual(key[0],second)
        first = coordination.save_snapshot(self.db,self.key,'stage_report',{'summary':'duplicate'})
        other = coordination.save_snapshot(self.db,key,'stage_report',{'summary':'duplicate'})
        self.assertNotEqual(first['snapshot_id'],other['snapshot_id'])
        self.assertEqual(other['run'],second)

    def test_phone_like_run_id_does_not_block_local_review_or_allow_personal_data(self):
        from relay import engine, gateway
        from tests.test_core import seed
        # Force the old failure deterministically, without introducing a real number.
        run = 'a' * 11 + '1' + '3' * 10 + 'b' * 10
        self.db.submit(self.spec(task()),self.cfg,gateway.check_text,seed,rid=run)
        key = self.db.claim()
        with self.assertRaisesRegex(gateway.Blocked, 'pii_phone'):
            gateway.check_text(run)
        def execute(db, key, cfg, arg, work, gate, prompt, review=None):
            (work/'a.py').write_text('x = 4')
            with self.assertRaisesRegex(gateway.Blocked, 'pii_phone'):
                review('unsafe example ' + run)
            self.assertEqual(coordination.list_stages(db,run=run,stage='review'), [])
            result = review('safe test result')
            return 'blocked',result['blocked']
        with patch.object(engine.container,'run',execute), patch.object(
                coordination,'wait_for_answer',return_value={'status':'timeout'}):
            result = engine.execute(self.db,key,self.cfg,'example',verify=lambda *_: 0)
        self.assertEqual(result, ('blocked','review_timeout'))
        row = coordination.list_stages(self.db,run=run,stage='review')[0]
        self.assertIn(run, row['evidence']['patch_ref'])
        snap = coordination.latest_snapshot(self.db,row['session_id'])
        self.assertNotIn('patch_ref',snap['payload'])
