"""Offline tests for T02: trusted one-shot plan dispatch.

Every test uses the synthetic Fixture/seed doubles in a temp directory.  No
network, credentials, real data or container is involved.
"""
import copy
import threading
from unittest import mock
from unittest.mock import patch

from relay import route, vision_config
from relay.route import RouteError
from tests.test_core import Fixture, seed, task


class PlanDispatch(Fixture):
    def setUp(self):
        super().setUp()
        self.cfg['auto_start'] = True

    def args(self, **changes):
        args = {
            'repo': str(self.repo),
            'public': True,
            'paths': ['a.py', 'b.py'],
            'tasks': [task()],
            'plan_id': 'PLAN-AUTO',
            'plan_version': 'v1',
            'source': 'plan',
            'source_id': 'src-auto',
        }
        args.update(changes)
        return args

    def dispatch(self, scan=None, export=None, **changes):
        return route.dispatch_plan(self.db, self.args(**changes), self.cfg,
                                   scan or (lambda _text: None), export or seed)

    def count(self, table):
        with self.db.tx() as conn:
            return conn.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]

    def run_count(self):
        return self.count('runs')

    def consent_count(self):
        return self.count('route_consents')

    def policy_count(self):
        return self.count('route_policy')

    def enable_vision(self, model='vision-1', enabled=True):
        self.vision_dir = self.root / 'vision'
        self.vision_dir.mkdir(exist_ok=True)
        profile = copy.deepcopy(vision_config.PROFILE_DEFAULTS)
        profile.update(id='main', name='main', protocol='openai',
                       api_base_url='https://api.openai.com/v1', model=model,
                       auth='none', timeout_seconds=10)
        self.vision_cfg = {'enabled': enabled, 'default_profile': 'main',
                           'profiles': [profile]}
        view = vision_config.save_config(self.vision_dir, self.vision_cfg, None)
        patcher = mock.patch.object(route, 'CONF', self.vision_dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        return view

    # ---- host gate and caller input ------------------------------------

    def test_requires_host_auto_start_and_other_policy_gates(self):
        del self.cfg['auto_start']
        with self.assertRaises(RouteError) as caught:
            self.dispatch()
        self.assertEqual(str(caught.exception), 'policy_auto_start_disabled')

        self.cfg['auto_start'] = True
        self.cfg['enabled'] = False
        with self.assertRaises(RouteError) as caught:
            self.dispatch()
        self.assertEqual(str(caught.exception), 'dispatch_disabled')
        self.cfg['enabled'] = True

        with self.assertRaises(RouteError) as caught:
            self.dispatch(source='main-controller')
        self.assertEqual(str(caught.exception), 'policy_source_required')
        with self.assertRaises(RouteError) as caught:
            self.dispatch(public=False)
        self.assertEqual(str(caught.exception), 'policy_public_required')

        self.assertEqual(self.run_count(), 0)
        self.assertEqual(self.consent_count(), 0)

    def test_client_cannot_supply_consent_approval_or_auto_flags(self):
        for name, value in [('consent', 'cns-000'), ('approved', True),
                            ('auto_start', True), ('approved_by', 'admin')]:
            bad = self.args()
            bad[name] = value
            with self.assertRaises(RouteError) as caught:
                route.dispatch_plan(self.db, bad, self.cfg,
                                    lambda _text: None, seed)
            self.assertEqual(str(caught.exception), 'invalid_arguments')
        self.assertEqual(self.run_count(), 0)
        self.assertEqual(self.consent_count(), 0)

    # ---- the one-shot transaction --------------------------------------

    def test_dispatch_once_records_policy_audit_and_consumes_policy_record(self):
        result = self.dispatch()
        self.assertFalse(result['reused'])
        self.assertEqual(self.run_count(), 1)
        checked = route.check_run(self.db, result['run'], self.cfg)
        self.assertTrue(checked['ok'])
        self.assertEqual(checked['consent_id'], result['consent_id'])
        self.assertEqual(checked['plan_id'], 'PLAN-AUTO')
        self.assertEqual(checked['source'], 'plan')

        events = route.events(self.db, result['consent_id'])
        self.assertEqual([event['action'] for event in events],
                         ['policy_authorized', 'policy_dispatched'])
        self.assertEqual({event['actor'] for event in events}, {'policy'})

        with self.db.tx() as conn:
            row = conn.execute(
                'SELECT status,used_run,plan_digest FROM route_consents '
                'WHERE consent_id=?', (result['consent_id'],)).fetchone()
            policy = conn.execute(
                'SELECT status,used_run,plan_digest FROM route_policy '
                'WHERE consent_id=?', (result['consent_id'],)).fetchone()
        self.assertEqual(row['status'], 'used')
        self.assertEqual(row['used_run'], result['run'])
        self.assertEqual(policy['status'], 'used')
        self.assertEqual(policy['used_run'], result['run'])
        self.assertEqual(policy['plan_digest'], checked['plan_digest'])
        self.assertEqual(route.pending(self.db), [])

    def test_engine_requires_matching_policy_and_run_digest(self):
        for index, (query, expected) in enumerate((
            ("DELETE FROM route_policy WHERE consent_id=?", "policy_binding_invalid"),
            ("UPDATE route_policy SET used_run='other' WHERE consent_id=?", "policy_binding_invalid"),
            ("UPDATE route_policy SET status='pending' WHERE consent_id=?", "policy_binding_invalid"),
            ("UPDATE route_policy SET plan_digest='changed' WHERE consent_id=?", "policy_binding_invalid"),
            ("UPDATE route_runs SET plan_digest='changed' WHERE consent_id=?", "consent_corrupt"),
        )):
            with self.subTest(query=query):
                result = self.dispatch(plan_id='binding-' + str(index))
                self.assertTrue(route.check_run(self.db, result['run'], self.cfg)['ok'])
                with self.db.tx() as conn:
                    conn.execute(query, (result['consent_id'],))
                with self.assertRaisesRegex(RouteError, expected):
                    route.check_run(self.db, result['run'], self.cfg)
                self.db.cancel(result['run'])

    def test_repeat_call_returns_the_existing_run_as_reused(self):
        first = self.dispatch()
        again = self.dispatch()
        self.assertTrue(again['reused'])
        self.assertEqual(again['run'], first['run'])
        self.assertEqual(again['consent_id'], first['consent_id'])
        self.assertEqual(self.run_count(), 1)
        self.assertEqual(self.consent_count(), 1)
        self.assertEqual(self.policy_count(), 1)
        self.assertEqual(len(route.events(self.db, first['consent_id'])), 2)

    def test_renaming_a_plan_does_not_duplicate_work(self):
        self.dispatch()
        with self.assertRaisesRegex(RouteError,'duplicate_task_existing_run'):
            self.dispatch(plan_id='another')
        with self.assertRaisesRegex(RouteError,'overlapping_active_work'):
            self.dispatch(plan_version='v2',tasks=[dict(task(),goal='different')])
        self.assertEqual(self.run_count(),1)

    def test_concurrent_calls_create_exactly_one_run(self):
        barrier = threading.Barrier(4)
        results = []
        errors = []

        def worker():
            barrier.wait()
            try:
                results.append(route.dispatch_plan(
                    self.db, self.args(), self.cfg, lambda _text: None, seed))
            except Exception as exc:  # pragma: no cover - assertion below
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 4)
        self.assertEqual(len({item['run'] for item in results}), 1)
        self.assertEqual(sum(1 for item in results if not item['reused']), 1)
        self.assertEqual(self.run_count(), 1)
        self.assertEqual(self.consent_count(), 1)
        self.assertEqual(self.policy_count(), 1)

    # ---- revocation and prior consents --------------------------------

    def test_revoked_plan_is_never_redispatched(self):
        first = self.dispatch()
        route.revoke(self.db, first['consent_id'])
        with self.assertRaises(RouteError) as caught:
            route.check_run(self.db, first['run'], self.cfg)
        self.assertEqual(str(caught.exception), 'consent_revoked')
        with self.assertRaises(RouteError) as caught:
            self.dispatch()
        self.assertEqual(str(caught.exception), 'policy_revoked')
        self.assertEqual(self.run_count(), 1)
        self.assertEqual(self.consent_count(), 1)

        # A different plan identity is still a new plan and may dispatch.
        second = self.dispatch(plan_id='PLAN-AUTO-2')
        self.assertFalse(second['reused'])
        self.assertEqual(self.run_count(), 2)

    def test_existing_pending_or_approved_consent_is_not_taken_over(self):
        summary = route.prepare(self.db, self.args(), self.cfg,
                                lambda _text: None, seed)
        self.assertEqual(summary['status'], 'pending')
        with self.assertRaises(RouteError) as caught:
            self.dispatch()
        self.assertEqual(str(caught.exception), 'policy_consent_exists')
        self.assertEqual(self.run_count(), 0)

        route.approve(self.db, summary['consent_id'])
        with self.assertRaises(RouteError) as caught:
            self.dispatch()
        self.assertEqual(str(caught.exception), 'policy_consent_exists')
        self.assertEqual(self.run_count(), 0)

        route.revoke(self.db, summary['consent_id'])
        with self.assertRaises(RouteError) as caught:
            self.dispatch()
        self.assertEqual(str(caught.exception), 'policy_revoked')
        self.assertEqual(self.run_count(), 0)

    # ---- change, scan and untracked checks -----------------------------

    def test_material_or_destination_change_refuses_replay(self):
        first = self.dispatch()

        def changed_export(repo, dest, paths, scan):
            dest.mkdir()
            (dest / 'a.py').write_text('x = 2\n')
            (dest / 'b.py').write_text('y = 1\n')

        with self.assertRaises(RouteError) as caught:
            self.dispatch(export=changed_export)
        self.assertEqual(str(caught.exception), 'policy_plan_changed')
        self.assertEqual(self.run_count(), 1)

        original = self.cfg['model']
        self.cfg['model'] = 'changed-model'
        try:
            with self.assertRaises(RouteError) as caught:
                self.dispatch()
            self.assertEqual(str(caught.exception), 'policy_plan_changed')
        finally:
            self.cfg['model'] = original
        self.assertEqual(self.run_count(), 1)
        self.assertEqual(first['reused'], False)

    def test_scan_rejection_and_untracked_rule_still_apply(self):
        def blocked(text):
            if 'FORBIDDEN' in text:
                raise ValueError('blocked_text')

        bad = [task()]
        bad[0]['goal'] = 'FORBIDDEN'
        with self.assertRaises(ValueError) as caught:
            self.dispatch(scan=blocked, tasks=bad)
        self.assertEqual(str(caught.exception), 'blocked_text')
        self.assertEqual(self.run_count(), 0)

        fake = {'git': False, 'dirty': [], 'untracked': ['a.py'], 'head': None}
        with patch.object(route.workspace, 'repo_facts', return_value=fake):
            with self.assertRaises(RouteError) as caught:
                self.dispatch()
            self.assertEqual(str(caught.exception), 'untracked_confirmation_required')
        self.assertEqual(self.run_count(), 0)

        seen = []
        result = self.dispatch(scan=seen.append, confirm_untracked=True)
        self.assertFalse(result['reused'])
        self.assertTrue(any('PLAN-AUTO' in text for text in seen))

    # ---- vision binding -------------------------------------------------

    def test_vision_true_requires_enabled_binding(self):
        missing = self.root / 'no-vision-config'
        with mock.patch.object(route, 'CONF', missing):
            with self.assertRaises(RouteError) as caught:
                self.dispatch(vision=True)
        self.assertEqual(str(caught.exception), 'vision_unavailable')
        self.assertEqual(self.run_count(), 0)

    def test_vision_true_dispatches_only_the_enabled_version(self):
        view = self.enable_vision()
        result = self.dispatch(vision=True)
        checked = route.check_run(self.db, result['run'], self.cfg)
        self.assertEqual(checked['vision_version'], view['version'])
        self.assertEqual(checked['vision_destination']['model'], 'vision-1')
        events = route.events(self.db, result['consent_id'])
        self.assertEqual({event['actor'] for event in events}, {'policy'})

        new_cfg = copy.deepcopy(self.vision_cfg)
        new_cfg['profiles'][0]['model'] = 'vision-2'
        vision_config.save_config(self.vision_dir, new_cfg, view['version'])
        with self.assertRaises(RouteError) as caught:
            self.dispatch(vision=True)
        self.assertEqual(str(caught.exception), 'policy_plan_changed')
        self.assertEqual(self.run_count(), 1)


if __name__ == '__main__':
    import unittest
    unittest.main()
