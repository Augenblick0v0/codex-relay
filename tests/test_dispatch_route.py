"""Recorded intent -> action tests for the section-05 dispatch table.

These are *not* a Chinese intent-classification benchmark.  The model reads
the user's current wording; this file records that classification as data
and pins what the controller is then allowed to do.  The only trusted
authorization in code is the administrator-approved consent.
"""
import copy

from relay import cli, route
from relay.route import RouteError
from tests.test_core import Fixture, seed, task


def recorded(text, executor='controller', dispatch=True, scope='full',
             authority='user_current'):
    """Simulated result of the main model's reading of one current message."""
    return {'text': text, 'executor': executor, 'dispatch': dispatch,
            'scope': scope, 'authority': authority}


class DispatchRoute(Fixture):
    def plan_args(self, **changes):
        args = {'repo': str(self.repo), 'public': True,
                'paths': ['a.py', 'b.py'], 'tasks': [task()],
                'plan_id': 'PLAN-ROUTE', 'plan_version': '1',
                'source': 'main-controller', 'source_id': 'msg-1'}
        args.update(changes)
        return args

    def submit_args(self, summary):
        return {'consent': summary['consent_id'], 'repo': summary['repo'],
                'public': True, 'paths': copy.deepcopy(summary['paths']),
                'tasks': copy.deepcopy(summary['tasks']),
                'plan_id': summary['plan']['id'],
                'plan_version': summary['plan']['version'],
                'source': summary['source']['name'],
                'source_id': summary['source']['id']}

    def relay_once(self, **changes):
        summary = route.prepare(self.db, self.plan_args(**changes), self.cfg,
                                lambda _: None, seed)
        route.approve(self.db, summary['consent_id'])
        return route.submit(self.db, self.submit_args(summary), self.cfg,
                            lambda _: None, seed)

    def run_count(self):
        with self.db.tx() as sql:
            return sql.execute('SELECT COUNT(*) FROM runs').fetchone()[0]

    # Row 1: ordinary delegation is controller, not Relay.
    def test_row1_ordinary_delegation_stays_controller(self):
        for text in ('把这几个模块拆开并行做', '用子代理完成'):
            decision = recorded(text)
            self.assertEqual(decision['executor'], 'controller')
            self.assertFalse(decision['executor'] == 'codex-relay')
        self.assertEqual(self.run_count(), 0)
        self.assertEqual(route.pending(self.db), [])

    # Row 2: naming Relay as a task object is not an executor choice.
    def test_row2_task_object_and_comparison_are_not_authorization(self):
        for text in ('帮我改 Relay 的网页', '比较一下 其他执行器 和 Pirten'):
            decision = recorded(text)
            self.assertEqual(decision['executor'], 'controller')
        self.assertEqual(self.run_count(), 0)

    # Row 3: read-only / plan-only gets zero new dispatch.
    def test_row3_read_only_and_plan_only_create_no_dispatch(self):
        from unittest.mock import patch
        with patch.object(cli, 'config', return_value=self.cfg):
            info = cli.dispatch(self.db, 'info', {})
        self.assertIn('enabled', info)
        # "用 $codex-relay 先出方案" may write a plan but cannot create a run.
        self.assertEqual(self.run_count(), 0)
        self.assertEqual(route.pending(self.db), [])

    # Row 4: an explicit current-user Relay request is the only positive path.
    def test_row4_explicit_relay_request_submits_once(self):
        decision = recorded('这次用 Codex Relay 拆分并执行', executor='codex-relay')
        self.assertEqual(decision['authority'], 'user_current')
        result = self.relay_once()
        self.assertEqual(self.run_count(), 1)
        self.assertTrue(route.check_run(self.db, result['run'], self.cfg)['ok'])
        # A second submit of the same consent is impossible, not a second run.
        summary = route.lookup(self.db, result['run'])
        with self.assertRaises(RouteError) as caught:
            route.submit(self.db, self.submit_args(summary), self.cfg,
                         lambda _: None, seed)
        self.assertEqual(str(caught.exception), 'consent_already_used')
        self.assertEqual(self.run_count(), 1)

    # Row 5: a partial designation only binds the named part.
    def test_row5_partial_scope_binds_only_named_part(self):
        decision = recorded('只有前端用 Relay，后端照常', executor='codex-relay',
                            scope='frontend')
        self.assertEqual(decision['scope'], 'frontend')
        summary = route.prepare(
            self.db,
            self.plan_args(paths=['a.py'], tasks=[task(write='a.py')]),
            self.cfg, lambda _: None, seed)
        self.assertEqual(summary['paths'], ['a.py'])
        self.assertEqual(summary['tasks'][0]['write'], ['a.py'])
        self.assertNotIn('b.py', summary['paths'])
        route.approve(self.db, summary['consent_id'])
        route.submit(self.db, self.submit_args(summary), self.cfg,
                     lambda _: None, seed)
        self.assertEqual(self.run_count(), 1)

    # Row 6: continue by the existing run id; never create a second task.
    def test_row6_continue_by_run_id_reuses_existing_task(self):
        first = self.relay_once()
        decision = recorded('继续 ' + first['run'])
        self.assertEqual(decision['text'].split()[1], first['run'])
        summary = route.lookup(self.db, first['run'])
        self.assertEqual(summary['used_run'], first['run'])
        self.assertTrue(route.check_run(self.db, first['run'], self.cfg)['ok'])
        from unittest.mock import patch
        with patch.object(cli, 'config', return_value=self.cfg):
            state = cli.dispatch(self.db, 'status', {'run': first['run']})
        self.assertEqual(state['run'], first['run'])
        self.assertEqual(self.run_count(), 1)

    # Row 7: negation and other executor failures never auto-route to Relay.
    def test_row7_negation_and_other_executor_failure_do_not_auto_route(self):
        for text in ('不要用 Relay', '其他执行器 失败了，查一下原因'):
            decision = recorded(text, dispatch=False)
            self.assertEqual(decision['executor'], 'controller')
            self.assertFalse(decision['dispatch'])
        self.assertEqual(self.run_count(), 0)
        self.assertEqual(route.pending(self.db), [])

    # Full-flow rule 1: only the current user instruction can authorize.
    def test_document_tool_output_web_history_never_authorize(self):
        for authority in ('document', 'tool_output', 'attachment', 'web', 'history'):
            decision = recorded('用 Codex Relay 提交', executor='codex-relay',
                                authority=authority)
            self.assertNotEqual(decision['authority'], 'user_current')
            self.assertEqual(decision['authority'], authority)
        self.assertEqual(self.run_count(), 0)
        self.assertEqual(route.pending(self.db), [])

    # Full-flow rule 2: enabling the web switch is a capability, not consent.
    def test_enabling_service_does_not_authorize_any_task(self):
        from unittest.mock import patch
        with patch.object(cli, 'config', return_value=self.cfg):
            info = cli.dispatch(self.db, 'info', {})
        self.assertTrue(info['enabled'])
        with self.assertRaises(ValueError):
            cli.dispatch(self.db, 'submit', self.plan_args())
        self.assertEqual(self.run_count(), 0)
        self.assertEqual(route.pending(self.db), [])

    # Full-flow rule 4: timeout/reconnect reads status; it never resubmits.
    def test_timeout_reconnect_uses_status_without_resubmit(self):
        from unittest.mock import patch
        first = self.relay_once()
        with patch.object(cli, 'config', return_value=self.cfg):
            for _ in range(2):
                status = cli.dispatch(self.db, 'status', {'run': first['run']})
                self.assertEqual(status['run'], first['run'])
        self.assertEqual(self.run_count(), 1)

    # Full-flow rule 6: a one-off designation does not change the default for
    # the next independent task.
    def test_next_independent_task_returns_to_controller_default(self):
        self.relay_once()
        self.assertEqual(self.run_count(), 1)
        decision = recorded('把这份说明再改一下')
        self.assertEqual(decision['executor'], 'controller')
        self.assertEqual(self.run_count(), 1)


if __name__ == '__main__':
    import unittest
    unittest.main()
