"""No network, credentials, production data or real container needed."""
import hashlib
import json
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from relay import cli, container, engine, followup, guard, retention, route, transport, workspace, gateway
from tests.test_core import Fixture, seed, task
from tests.test_handoff import events_for_report, fake_proc


class Followup(Fixture):
    def setUp(self):
        super().setUp()
        args = dict(self.spec(task(), task('B', 'b.py')), plan_id='plan', plan_version='1',
                    source='main-controller', source_id='fixture')
        summary = route.prepare(self.db, args, self.cfg, lambda _: None, seed)
        self.consent = summary['consent_id']
        route.approve(self.db, self.consent)
        self.run_id = route.submit(self.db, dict(args, consent=self.consent), self.cfg,
                                   lambda _: None, seed)['run']
        self.key = self.db.claim()
        self.sid = self.db.ledger.current_session(*self.key)['session_id']
        self.thread = str(uuid4())
        self.cfg.update(pin=dict(manifest_id='pin', codex_version='test'),
                        authorization=route.check_run(self.db, self.run_id, self.cfg))
        self.db.ledger.update_session(self.sid, thread_id=self.thread)

        def guest(db, key, cfg, secret, work, gate_dir, prompt):
            self.record(3)
            (work / 'a.py').write_text('x = 2\n')
            return 'done', 'DONE update'

        result = engine.execute(self.db, self.key, self.cfg, 'fixture',
                                run=guest, verify=lambda *a: 0)
        self.assertEqual(result, ('done', 'verified'))
        self.db.finish(self.key, *result)
        self.prior = self.db.ledger.session(self.sid)
        self.status = dict(state='retained', has_history=True, expires_at=int(time.time()) + 3600)
        self.feedback = dict(session_id=self.sid, version=self.db.get(self.key)['version'],
                             feedback='Check the boundary with a second fixture.')
        self.patch = self.db.root / self.run_id / 'A' / 'result.patch'
        self.prev_bytes = self.patch.read_bytes()
        self.mock = self.enterContext(patch.object(retention, 'public_status', return_value=self.status))
        archive = json.dumps(dict(type='session_meta', payload=dict(id=self.thread))).encode()
        self.enterContext(patch.object(retention, 'history', return_value=(None, archive)))
        self.enterContext(patch.object(guard, 'pin', return_value=self.cfg))

    def record(self, count):
        s = self.db.ledger.current_session(*self.key)
        for _ in range(count):
            self.db.reserve(self.key, s['ordinal'], 80)
            req = self.db.ledger.begin_request(s['session_id'], meta={'provider': 'text'})
            self.db.ledger.finish_request(req, sent=1, delivered=1, upstream_status=200,
                local_status=200, usage=dict(input_tokens=50, output_tokens=10, total_tokens=60))

    def enqueue(self):
        return followup.enqueue(self.db, self.cfg, [self.feedback])

    def claim(self):
        self.assertEqual(self.enqueue()['queued'], ['A'])
        self.assertEqual(self.db.get(self.key)['state'], 'queued')
        self.assertEqual(self.db.get(self.key)['calls'], 3)
        self.assertEqual(self.db.claim(), self.key)
        return self.db.ledger.current_session(*self.key)

    def test_same_thread_budget_and_scoped_patch(self):
        current = self.claim()
        self.assertEqual(current['ordinal'], 2)
        self.assertEqual(current['predecessor_id'], self.sid)
        with self.assertRaises(ValueError):
            self.enqueue()

        def guest(db, key, cfg, secret, work, gate_dir, prompt):
            self.assertEqual(cfg['resume']['thread_id'], self.thread)
            self.assertEqual(cfg['stop_at'], 77)
            self.assertEqual(cfg['handoff_at'], 75)
            self.assertIn('second fixture', prompt)
            self.assertFalse((work / 'HANDOFF.md').exists())
            self.assertEqual((work / 'a.py').read_text(), 'x = 2\n')
            self.assertEqual((work / 'b.py').read_text(), 'y = 1\n')
            db.ledger.update_session(current['session_id'], thread_id=self.thread)
            self.record(2)
            (work / 'a.py').write_text('x = 3\n')
            return 'done', 'DONE tested'

        state = engine.execute(self.db, self.key, self.cfg, 'fixture', run=guest, verify=lambda *a: 0)
        self.db.finish(self.key, *state)
        self.assertEqual(state, ('done', 'verified'))
        self.assertEqual(self.db.ledger.session(self.sid), self.prior)
        self.assertEqual((self.patch.parent / 's1' / 'candidate.patch').read_bytes(), self.prev_bytes)
        self.assertIn(b'+x = 3', guard.check(self.db, self.patch).read_bytes())
        self.assertTrue(route.check_run(self.db, self.run_id, self.cfg)['ok'])
        item = cli.status(self.db, self.run_id)['jobs'][0]
        self.assertEqual(item['thread_calls'], 5)
        self.assertEqual(item['calls'], 2)
        self.assertEqual(item['resume_from'], self.sid)
        self.assertNotIn('followup', cli.COMMANDS)

    def test_duplicate_stale_or_revoked_never_enqueues(self):
        with self.assertRaises(ValueError):
            followup.enqueue(self.db, self.cfg, [self.feedback] * 2)
        with self.assertRaisesRegex(ValueError, 'stale_followup'):
            followup.enqueue(self.db, self.cfg, [dict(self.feedback, version=-5)])
        route.revoke(self.db, self.consent)
        with self.assertRaisesRegex(ValueError, 'consent_revoked'):
            self.enqueue()
        self.assertEqual(self.db.get(self.key)['state'], 'done')

    def test_expired_and_budget_exhausted_do_not_reopen(self):
        self.cfg['handoff_at'] = 3
        with self.assertRaisesRegex(ValueError, 'budget'):
            self.enqueue()
        self.cfg['handoff_at'] = 78
        self.mock.return_value = None
        with self.assertRaisesRegex(ValueError, 'history_unavailable'):
            self.enqueue()
        self.assertEqual(self.db.get(self.key)['state'], 'done')

    def test_tampered_candidate_and_history_after_queueing(self):
        s = self.claim()
        self.status['expires_at'] -= 1
        with self.assertRaisesRegex(ValueError, 'followup_changed'):
            followup.pickup(self.db, self.key, s, self.cfg)
        self.status['expires_at'] += 1
        self.patch.write_text('changed')
        with self.assertRaisesRegex(ValueError, 'artifact_changed'):
            followup.pickup(self.db, self.key, s, self.cfg)

    def test_closed_run_refused(self):
        (self.db.root / self.run_id / 'integration.json').write_text('{}')
        with self.assertRaisesRegex(ValueError, 'integration_closed'):
            self.enqueue()

    def test_damaged_reference_never_enqueued(self):
        item = dict(type='reasoning',summary=[],encrypted_content='[REDACTED_CREDENTIAL_EXAMPLE]')
        data = json.dumps(dict(type='response_item',payload=item)).encode()
        with patch.object(retention,'history',return_value=(None,data)), self.assertRaisesRegex(ValueError, 'reasoning_integrity'):
            self.enqueue()
        self.assertEqual(self.db.get(self.key)['state'],'done')

    def test_cancel_during_queue_preserves_history(self):
        self.enqueue()
        self.db.cancel(self.run_id)
        self.assertEqual(self.db.ledger.session(self.sid), self.prior)

    def test_restore_refuses_replacement_and_links(self):
        live = self.root / 'live'
        home = live / 'relay-session-fresh/home/.codex'
        home.mkdir(parents=True)
        name = f'rollout-2026-12-27T12-34-56-{self.thread}.jsonl'
        data = json.dumps(dict(type='session_meta', payload=dict(id=self.thread))).encode()
        rel = retention._check_rollout(name, data, self.thread)
        bind = followup._binding(self.db, self.prior, self.cfg)
        with patch.object(retention, 'history', return_value=(rel, data)):
            (home / 'sessions').symlink_to(self.root)
            with self.assertRaises(OSError):
                followup.restore(self.db, live, bind)
            self.assertFalse((self.root / '2026').exists())
            (home / 'sessions').unlink()
            path = followup.restore(self.db, live, bind)
            self.assertEqual(path, '/relay-state/relay-session-fresh/home/.codex/' + str(rel))
            self.assertEqual((home / rel).read_bytes(), data)
            with self.assertRaises(FileExistsError):
                followup.restore(self.db, live, bind)
            with self.assertRaises(ValueError):
                followup.restore(self.db, live, dict(bind, thread_id=str(uuid4())))

    def test_conversation_cannot_start_until_matching_thread_and_path(self):
        s = self.claim()
        cfg, prompt = followup.pickup(self.db, self.key, s, self.cfg)
        self.record(1)
        path = ('/relay-state/relay-session-xzy123/home/.codex/sessions/2026/12/27/'
                f'rollout-2026-12-27T10-11-12-{self.thread}.jsonl')
        for thread, returned in ((str(uuid4()), path), (self.thread, '/other'), (self.thread, path)):
            messages = events_for_report()
            messages[1]['result']['thread'] = dict(id=thread, ephemeral=False, turns=[{}], path=returned)
            proc = fake_proc(messages)
            gate = SimpleNamespace(stop=None, warning=False, live=None)
            with patch.object(followup, 'restore', return_value=path):
                result = container.dialog(proc, self.db, self.key, cfg, gate, prompt,
                    time.monotonic() + 10, review=lambda _: dict(text='Verify again.'))
            sent = [json.loads(line) for line in proc.stdin.getvalue().splitlines()]
            methods = [m['method'] for m in sent]
            self.assertIn('thread/resume', methods)
            self.assertNotIn('thread/start', methods)
            if thread != self.thread or returned != path:
                self.assertEqual(result, ('blocked', 'wrong_thread'))
                self.assertNotIn('turn/start', methods)
            else:
                self.assertEqual(result[0], 'done')
                self.assertEqual(methods.count('turn/start'), 2)
                self.assertEqual(self.db.ledger.current_session(*self.key)['thread_id'], self.thread)

    def test_transport_will_not_send_before_resume(self):
        s = self.claim()
        cfg, _ = followup.pickup(self.db, self.key, s, self.cfg)
        gate = transport.Gate(self.db, self.key, cfg, 'fixture')
        with self.assertRaisesRegex(ValueError, 'wrong_thread'):
            gate.before_send()
        self.assertEqual(self.db.ledger.requests(s['session_id']), [])

    def test_unchanged_work_is_not_an_additional_result(self):
        self.claim()
        result = engine.execute(self.db, self.key, self.cfg, 'fixture',
                                run=lambda *a: ('done', 'DONE'), verify=lambda *a: 0)
        self.assertEqual(result, ('blocked', 'same_evidence_no_progress'))
        self.assertEqual(self.patch.read_bytes(), self.prev_bytes)

    def test_changed_instruction_is_rejected_before_execution(self):
        current = self.claim()
        name = 'followup:' + current['session_id']
        value = self.db.meta(name)
        self.db.meta(name, dict(value, prompt='Unexpected extra work'))
        with self.assertRaisesRegex(ValueError, 'followup_changed'):
            followup.pickup(self.db, self.key, current, self.cfg)

    def test_carry_requires_consistent_link_and_budget(self):
        current = self.claim()
        prior_meta = json.loads(self.prior['meta'])
        self.db.ledger.update_session(current['session_id'], thread_id=self.thread, meta=prior_meta)
        self.record(2)
        self.db.finish(self.key, 'done', 'verified')
        for attributes in ({}, dict(resume_from=self.sid, prior_calls=1),
                           dict(resume_from=self.sid), dict(prior_calls=3),
                           dict(prior_calls=3, resume_from='other')):
            self.db.ledger.update_session(current['session_id'], meta=dict(prior_meta, **attributes))
            with self.assertRaisesRegex(ValueError, 'invalid_resume_chain'):
                followup._counter(self.db, self.db.ledger.current_session(*self.key), self.cfg)
        self.db.ledger.update_session(current['session_id'],
            meta=dict(prior_meta, prior_calls=3, resume_from=self.sid))
        self.assertEqual(followup._counter(self.db, self.db.ledger.current_session(*self.key), self.cfg), 5)

    def test_resume_requires_both_official_identifiers(self):
        s = self.claim()
        cfg, _ = followup.pickup(self.db, self.key, s, self.cfg)
        gate = transport.Gate(self.db, self.key, cfg, 'fixture')
        gate.thread_id = self.thread
        for headers in ({}, {'Thread-Id': self.thread},
                        {'Thread-Id': self.thread, 'Session-Id': str(uuid4())}):
            gate.client_headers = headers
            with self.assertRaisesRegex(ValueError, 'wrong_thread'):
                gate.before_send()

    def interrupted(self, phase='body', delivered=0):
        current = self.claim()
        sid = current['session_id']

        def guest(db, key, cfg, secret, work, gate_dir, prompt):
            db.ledger.update_session(sid, thread_id=self.thread)
            self.record(2)
            (work / 'a.py').write_text('x = 4\n')
            db.reserve(key, current['ordinal'], 80)
            rid = db.ledger.begin_request(sid, meta={'provider': 'text', 'transport_phase': phase})
            db.ledger.finish_request(rid, sent=1, delivered=delivered, terminal='timeout',
                                     upstream_status=200, local_status=400)
            return 'blocked', 'timeout'

        state = engine.execute(self.db, self.key, self.cfg, 'fixture', run=guest, verify=lambda *a: 0)
        self.assertEqual(state, ('blocked', 'timeout'))
        self.db.finish(self.key, *state)
        self.enterContext(patch.object(retention, '_lookup', return_value={'session_id': sid}))
        self.owner = self.enterContext(patch.object(retention, '_owned',
            return_value=dict(running=False, finished_at=1)))
        folder = self.patch.parent
        review = self.root / 'checked.patch'
        workspace.collect(folder/'base', folder/'s2/work', review, ['a.py'], gateway.check_text)
        self.feedback.update(session_id=sid, version=self.db.get(self.key)['version'],
                             recovery_digest=hashlib.sha256(review.read_bytes()).hexdigest())
        return sid

    def test_interrupted_recovery_carries_attempt_and_verified_work_without_replay(self):
        sid = self.interrupted()
        attempts = self.db.ledger.requests(sid)
        self.assertEqual(self.enqueue()['queued'], ['A'])
        self.assertEqual(self.db.claim(), self.key)
        fresh = self.db.ledger.current_session(*self.key)
        self.assertEqual((fresh['ordinal'], fresh['predecessor_id']), (3, sid))

        def guest(db, key, cfg, secret, work, gate_dir, prompt):
            self.assertEqual(cfg['resume']['thread_id'], self.thread)
            self.assertEqual((cfg['stop_at'], cfg['handoff_at']), (74, 72))
            self.assertIn('second fixture', prompt)
            self.assertEqual((work/'a.py').read_text(), 'x = 4\n')
            self.assertEqual(self.patch.read_bytes(), self.prev_bytes)
            db.ledger.update_session(fresh['session_id'], thread_id=self.thread)
            self.record(1)
            (work/'a.py').write_text('x = 5\n')
            return 'done', 'DONE verified'

        state = engine.execute(self.db, self.key, self.cfg, 'fixture', run=guest, verify=lambda *a: 0)
        self.db.finish(self.key, *state)
        self.assertEqual(state, ('done', 'verified'))
        self.assertEqual(self.db.ledger.requests(sid), attempts)
        self.assertEqual(cli.status(self.db, self.run_id)['jobs'][0]['thread_calls'], 7)
        self.assertIn(b'+x = 5', guard.check(self.db, self.patch).read_bytes())

    def test_interrupted_recovery_requires_reviewed_digest_and_stopped_owner(self):
        self.interrupted()
        old = self.feedback.pop('recovery_digest')
        with self.assertRaisesRegex(ValueError, 'incomplete_prior_session'):
            self.enqueue()
        self.feedback['recovery_digest'] = '0' * 64
        with self.assertRaisesRegex(ValueError, 'artifact_changed'):
            self.enqueue()
        self.feedback['recovery_digest'] = old
        self.owner.return_value = dict(running=True, finished_at=None)
        with self.assertRaisesRegex(ValueError, 'history_unavailable'):
            self.enqueue()
        self.assertEqual(self.db.get(self.key)['state'], 'blocked')
        self.assertFalse((self.patch.parent/'s2/recovery.patch').exists())

    def test_interrupted_recovery_refuses_delivered_response(self):
        self.interrupted(delivered=1)
        with self.assertRaisesRegex(ValueError, 'incomplete_prior_session'):
            self.enqueue()

    def test_interrupted_recovery_refuses_wrong_phase(self):
        self.interrupted(phase='headers')
        with self.assertRaisesRegex(ValueError, 'incomplete_prior_session'):
            self.enqueue()

    def lost_reply(self, delivered=0, verified=True):
        current = self.claim()
        sid = current['session_id']

        def guest(db, key, cfg, secret, work, gate_dir, prompt):
            db.ledger.update_session(sid, thread_id=self.thread)
            self.record(1)
            (work / 'a.py').write_bytes((self.patch.parent/'base/a.py').read_bytes())
            db.reserve(key, current['ordinal'], 80)
            rid = db.ledger.begin_request(sid, meta={'provider': 'text', 'transport_phase': 'verify'})
            db.ledger.finish_request(rid, sent=1, delivered=delivered, terminal='complete',
                                     usage=dict(verified=verified, input_tokens=44, output_tokens=23,
                                                total_tokens=67), upstream_status=200, local_status=200)
            return 'blocked', 'incomplete_turn'

        state = engine.execute(self.db, self.key, self.cfg, 'fixture', run=guest, verify=lambda *a: 0)
        self.assertEqual(state, ('blocked', 'incomplete_turn'))
        self.db.finish(self.key, *state)
        self.enterContext(patch.object(retention, '_lookup', return_value={'session_id': sid}))
        self.enterContext(patch.object(retention, '_owned', return_value=dict(running=False, finished_at=1)))
        self.feedback.update(session_id=sid, version=self.db.get(self.key)['version'],
                             recovery_digest=hashlib.sha256(b'').hexdigest())
        return sid

    def test_lost_verified_reply_only_resumes_reviewed_workspace(self):
        sid = self.lost_reply()
        original = self.db.ledger.requests(sid)
        self.assertEqual(self.enqueue()['queued'], ['A'])
        self.assertEqual(self.db.claim(), self.key)
        fresh = self.db.ledger.current_session(*self.key)
        self.assertEqual((fresh['ordinal'], fresh['predecessor_id']), (3, sid))
        cfg, prompt = followup.pickup(self.db, self.key, fresh, self.cfg)
        self.assertEqual((cfg['resume']['thread_id'], cfg['stop_at']), (self.thread, 75))
        self.assertEqual(cfg['resume']['recovery_reason'], 'incomplete_turn')
        self.assertEqual(guard.check(self.db, self.patch.parent/'s2/recovery.patch').read_bytes(), b'')
        self.assertEqual(self.db.ledger.requests(sid), original)
        (self.patch.parent/'s2/work/a.py').write_text('x = 9\n')
        with self.assertRaisesRegex(ValueError, 'artifact_changed'):
            followup.pickup(self.db, self.key, fresh, self.cfg)

    def test_lost_reply_rejects_successfully_delivered_response(self):
        self.lost_reply(delivered=1)
        with self.assertRaisesRegex(ValueError, 'incomplete_prior_session'):
            self.enqueue()

    def test_lost_reply_rejects_unverified_completion(self):
        self.lost_reply(verified=False)
        with self.assertRaisesRegex(ValueError, 'incomplete_prior_session'):
            self.enqueue()
