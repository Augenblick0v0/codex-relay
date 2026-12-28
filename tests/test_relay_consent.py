"""Offline tests for T11 consent-gated routing.

No network, no real credential and no container: every export is the synthetic
``tests.test_core.seed`` double and all vision config lives in a temp dir.
"""
import copy
import json
from pathlib import Path
from unittest import mock
from unittest.mock import patch

from relay import cli, route, vision_config
from relay.route import RouteError
from tests.test_core import Fixture, seed, task


class RelayConsent(Fixture):
    def plan_args(self, **changes):
        args = {
            'repo': str(self.repo),
            'public': True,
            'paths': ['a.py', 'b.py'],
            'tasks': [task()],
            'plan_id': 'PLAN-17',
            'plan_version': 'v3',
            'source': 'plan',
            'source_id': 'src-42',
        }
        args.update(changes)
        return args

    def prepare(self, **changes):
        return route.prepare(self.db, self.plan_args(**changes), self.cfg,
                             lambda _: None, seed)

    def ready(self, **changes):
        summary = self.prepare(**changes)
        route.approve(self.db, summary['consent_id'])
        return summary

    def submit_args(self, summary):
        return {
            'consent': summary['consent_id'],
            'repo': summary['repo'],
            'public': True,
            'paths': copy.deepcopy(summary['paths']),
            'tasks': copy.deepcopy(summary['tasks']),
            'plan_id': summary['plan']['id'],
            'plan_version': summary['plan']['version'],
            'source': summary['source']['name'],
            'source_id': summary['source']['id'],
        }

    def submit_ready(self, summary):
        return route.submit(self.db, self.submit_args(summary), self.cfg,
                            lambda _: None, seed)

    def run_count(self):
        with self.db.tx() as sql:
            return sql.execute('SELECT COUNT(*) FROM runs').fetchone()[0]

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

    # ---- prepare is only a request -------------------------------------

    def test_prepare_is_pending_redacted_and_not_an_approval(self):
        summary = self.prepare()
        self.assertEqual(summary['status'], 'pending')
        self.assertEqual([x['consent_id'] for x in route.pending(self.db)],
                         [summary['consent_id']])
        self.assertTrue({'consent_id', 'plan', 'source', 'repo', 'paths',
                         'tasks', 'destination', 'material', 'baseline',
                         'plan_digest', 'vision', 'vision_version'} <= set(summary))
        self.assertEqual(summary['material']['count'], 2)
        self.assertIsNone(summary['vision'])
        self.assertEqual(summary['vision_version'], '')
        self.assertEqual(self.run_count(), 0)
        with self.assertRaises(RouteError) as caught:
            route.submit(self.db, self.submit_args(summary), self.cfg,
                         lambda _: None, seed)
        self.assertEqual(str(caught.exception), 'consent_not_approved')
        names = {t['name'] for t in cli.response(
            self.db, dict(id=1, method='tools/list'))['result']['tools']}
        self.assertIn('prepare', names)
        self.assertNotIn('approve', names)
        self.assertNotIn('revoke', names)
        with self.assertRaises(KeyError):
            cli.dispatch(self.db, 'approve', {})

    def test_mcp_prepare_then_admin_approve_then_mcp_submit(self):
        with patch.object(cli, 'config', return_value=self.cfg), \
                patch.object(cli.gateway, 'check_text', lambda _text: None), \
                patch.object(cli.workspace, 'export', seed):
            summary = cli.dispatch(self.db, 'prepare', self.plan_args())
            route.approve(self.db, summary['consent_id'])
            with patch.object(cli.guard,'ready',return_value=True):
                result = cli.dispatch(self.db, 'submit', self.submit_args(summary))
        self.assertEqual(result['consent_id'], summary['consent_id'])
        self.assertEqual(self.run_count(), 1)
        self.assertTrue(route.check_run(self.db, result['run'], self.cfg)['ok'])

    def test_approval_is_required_and_idempotent_then_consent_is_single_use(self):
        summary = self.prepare()
        self.assertEqual(route.approve(self.db, summary['consent_id'])['status'],
                         'approved')
        self.assertEqual(route.approve(self.db, summary['consent_id'])['status'],
                         'approved')
        first = self.submit_ready(summary)
        with self.assertRaises(RouteError) as caught:
            self.submit_ready(summary)
        self.assertEqual(str(caught.exception), 'consent_already_used')
        self.assertEqual(self.run_count(), 1)
        self.assertEqual(route.lookup(self.db, first['run'])['consent_id'],
                         summary['consent_id'])
        self.assertEqual(route.lookup(self.db, summary['consent_id'])['used_run'],
                         first['run'])
        self.assertEqual(route.lookup(self.db, 'PLAN-17')['consent_id'],
                         summary['consent_id'])
        with self.assertRaises(RouteError) as caught:
            route.approve(self.db, summary['consent_id'])
        self.assertEqual(str(caught.exception), 'consent_not_pending')
        self.assertEqual([e['action'] for e in route.events(
            self.db, summary['consent_id'])],
                         ['prepared', 'approved', 'submitted'])

    def test_revoke_pending_and_used_consents(self):
        pending = self.prepare()
        self.assertEqual(route.revoke(self.db, pending['consent_id'])['status'],
                         'revoked')
        self.assertEqual(route.pending(self.db), [])
        with self.assertRaises(RouteError) as caught:
            route.approve(self.db, pending['consent_id'])
        self.assertEqual(str(caught.exception), 'consent_revoked')
        with self.assertRaises(RouteError) as caught:
            route.submit(self.db, self.submit_args(pending), self.cfg,
                         lambda _: None, seed)
        self.assertEqual(str(caught.exception), 'consent_revoked')

        summary = self.ready()
        run = self.submit_ready(summary)['run']
        self.assertEqual(route.check_run(self.db, run, self.cfg)['ok'], True)
        route.revoke(self.db, summary['consent_id'])
        with self.assertRaises(RouteError) as caught:
            route.check_run(self.db, run, self.cfg)
        self.assertEqual(str(caught.exception), 'consent_revoked')

    # ---- live verification and immutable scope -------------------------

    def test_check_run_returns_verified_dict_and_flags_live_changes(self):
        summary = self.ready()
        run = self.submit_ready(summary)['run']
        checked = route.check_run(self.db, run, self.cfg)
        self.assertTrue(checked['ok'])
        self.assertEqual(checked['consent_id'], summary['consent_id'])
        self.assertEqual(checked['plan_id'], 'PLAN-17')
        self.assertEqual(checked['plan_version'], 'v3')
        self.assertEqual(checked['source_id'], 'src-42')
        self.assertEqual(checked['vision_version'], '')
        self.assertEqual(checked['vision'], False)

        changed = dict(self.cfg, enabled=False)
        with self.assertRaises(RouteError) as caught:
            route.check_run(self.db, run, changed)
        self.assertEqual(str(caught.exception), 'dispatch_disabled')
        changed = dict(self.cfg, public_repositories=[])
        with self.assertRaises(RouteError) as caught:
            route.check_run(self.db, run, changed)
        self.assertEqual(str(caught.exception), 'repository_not_approved')
        changed = dict(self.cfg, model='another-model')
        with self.assertRaises(RouteError) as caught:
            route.check_run(self.db, run, changed)
        self.assertEqual(str(caught.exception), 'destination_changed')

        (self.db.root / run / 'base' / 'a.py').write_text('tampered\n')
        with self.assertRaises(RouteError) as caught:
            route.check_run(self.db, run, self.cfg)
        self.assertEqual(str(caught.exception), 'snapshot_changed')

    def test_check_run_detects_baseline_and_consent_digest_changes(self):
        summary = self.ready()
        run = self.submit_ready(summary)['run']
        fake = {'git': False, 'dirty': ['a.py'], 'untracked': [], 'head': None}
        with patch.object(route.workspace, 'repo_facts', return_value=fake):
            with self.assertRaises(RouteError) as caught:
                route.check_run(self.db, run, self.cfg)
        self.assertEqual(str(caught.exception), 'baseline_changed')

        with self.db.tx() as conn:
            conn.execute('UPDATE route_consents SET plan_digest=? WHERE consent_id=?',
                         ('0' * 64, summary['consent_id']))
        with self.assertRaises(RouteError) as caught:
            route.check_run(self.db, run, self.cfg)
        self.assertEqual(str(caught.exception), 'consent_corrupt')

    def test_submit_rejects_scope_plan_version_and_source_mismatch(self):
        summary = self.ready()
        bad = self.submit_args(summary)
        bad['tasks'] = [task('B', 'b.py')]
        with self.assertRaises(RouteError) as caught:
            route.submit(self.db, bad, self.cfg, lambda _: None, seed)
        self.assertEqual(str(caught.exception), 'plan_mismatch')
        for field, value in [('plan_version', 'v4'), ('plan_id', 'PLAN-18'),
                             ('source', 'other'), ('source_id', 'src-99')]:
            bad = self.submit_args(summary)
            bad[field] = value
            with self.assertRaises(RouteError) as caught:
                route.submit(self.db, bad, self.cfg, lambda _: None, seed)
            self.assertEqual(str(caught.exception), 'plan_mismatch')
        self.assertEqual(self.run_count(), 0)
        # Failed comparisons never consume the approval.
        self.submit_ready(summary)
        self.assertEqual(self.run_count(), 1)

    def test_submit_rejects_destination_material_and_baseline_change(self):
        summary = self.ready()
        original_model = self.cfg['model']
        self.cfg['model'] = 'changed-model'
        with self.assertRaises(RouteError) as caught:
            self.submit_ready(summary)
        self.assertEqual(str(caught.exception), 'destination_changed')
        self.cfg['model'] = original_model

        state = {'a': 'x = 1\n'}
        def changing_export(repo, dest, paths, scan):
            dest.mkdir()
            (dest / 'a.py').write_text(state['a'])
            (dest / 'b.py').write_text('y = 1\n')
        s = route.prepare(self.db, self.plan_args(plan_id='PLAN-18'), self.cfg,
                          lambda _: None, changing_export)
        route.approve(self.db, s['consent_id'])
        state['a'] = 'x = 2\n'
        with self.assertRaises(RouteError) as caught:
            route.submit(self.db, self.submit_args(s), self.cfg,
                         lambda _: None, changing_export)
        self.assertEqual(str(caught.exception), 'material_changed')

        s2 = self.ready(plan_id='PLAN-19')
        fake = {'git': False, 'dirty': ['a.py'], 'untracked': [], 'head': None}
        with patch.object(route.workspace, 'repo_facts', return_value=fake):
            with self.assertRaises(RouteError) as caught:
                self.submit_ready(s2)
        self.assertEqual(str(caught.exception), 'baseline_changed')
        self.assertEqual(self.run_count(), 0)

    def test_prepare_while_service_disabled_still_needs_the_gate(self):
        self.cfg['enabled'] = False
        summary = self.ready()
        with self.assertRaises(ValueError) as caught:
            self.submit_ready(summary)
        self.assertEqual(str(caught.exception), 'dispatch_disabled')
        self.cfg['enabled'] = True
        self.submit_ready(summary)
        self.assertEqual(self.run_count(), 1)

    # ---- vision binding -------------------------------------------------

    def test_vision_consent_requires_confirmation_and_check_run_exposes_version(self):
        view = self.enable_vision()
        summary = self.prepare(vision=True)
        self.assertIsNotNone(summary['vision'])
        self.assertEqual(summary['vision_version'], view['version'])
        self.assertEqual(summary['vision']['version'], view['version'])
        self.assertEqual(summary['vision']['destination']['model'], 'vision-1')
        notice = json.dumps(summary['vision'], ensure_ascii=False)
        self.assertIn('图片', notice)
        self.assertIn('文字', notice)
        self.assertTrue(summary['vision']['image_export'])
        self.assertTrue(summary['vision']['text_handoff'])

        with self.assertRaises(RouteError) as caught:
            route.approve(self.db, summary['consent_id'])
        self.assertEqual(str(caught.exception), 'vision_confirmation_required')
        self.assertEqual(route.pending(self.db)[0]['status'], 'pending')
        route.approve(self.db, summary['consent_id'], confirm_vision=True)
        run = self.submit_ready(summary)['run']
        checked = route.check_run(self.db, run, self.cfg)
        self.assertEqual(checked['vision_version'], view['version'])
        self.assertEqual(checked['vision_destination']['model'], 'vision-1')
        self.assertEqual(checked['vision_destination']['api_base_url'],
                         'https://api.openai.com/v1')

    def test_vision_version_change_blocks_submit_and_check_run(self):
        view = self.enable_vision()
        summary = self.prepare(vision=True)
        route.approve(self.db, summary['consent_id'], confirm_vision=True)
        new_cfg = copy.deepcopy(self.vision_cfg)
        new_cfg['profiles'][0]['model'] = 'vision-2'
        vision_config.save_config(self.vision_dir, new_cfg, view['version'])
        with self.assertRaises(RouteError) as caught:
            self.submit_ready(summary)
        self.assertEqual(str(caught.exception), 'vision_version_changed')

        # Fresh consent on the new version succeeds, then even a config edit
        # after submit is caught by the engine's check_run call.
        view2 = vision_config.read_config(self.vision_dir)
        summary2 = self.prepare(vision=True, plan_id='PLAN-20')
        route.approve(self.db, summary2['consent_id'], confirm_vision=True)
        run = self.submit_ready(summary2)['run']
        newer = copy.deepcopy(new_cfg)
        newer['profiles'][0]['model'] = 'vision-3'
        vision_config.save_config(self.vision_dir, newer, view2['version'])
        with self.assertRaises(RouteError) as caught:
            route.check_run(self.db, run, self.cfg)
        self.assertEqual(str(caught.exception), 'vision_version_changed')

    def test_vision_disabled_cannot_be_bound(self):
        missing = self.root / 'no-vision-config'
        with mock.patch.object(route, 'CONF', missing):
            with self.assertRaises(RouteError) as caught:
                self.prepare(vision=True)
        self.assertEqual(str(caught.exception), 'vision_unavailable')
        self.assertEqual(self.run_count(), 0)


if __name__ == '__main__':
    import unittest
    unittest.main()
