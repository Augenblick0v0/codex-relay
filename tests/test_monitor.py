"""Offline controller tests. The clock advances only during fetch or sleep."""

import json
import unittest
from unittest.mock import patch

from relay import monitor as controller


def job(name='build', state='running', version=1, session=1, **extra):
    return dict(name=name, state=state, version=version, session=session,
                reason='', **extra)


def review(stage_id='r', status='pending', version=0, **extra):
    return dict(task='build', stage_id=stage_id, stage='review', status=status,
                version=version, **extra)


def interruption(state='paused', name='build', retries=2):
    return dict(name=name, state=state, reason='timeout', retries=retries,
                limit=2, next_at=None if state == 'paused' else 123)


def event(cursor, jobs=(), reviews=(), interruptions=(), **fields):
    result = dict(run='demo', cursor=cursor, reason='change', jobs=list(jobs),
                  reviews=list(reviews), interruptions=list(interruptions),
                  integration={})
    result.update(fields)
    return result


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        if seconds <= 0:
            raise AssertionError('non-positive sleep')
        self.sleeps.append(seconds)
        self.now += seconds


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        clock_patch = patch.object(controller, 'time', self.clock)
        clock_patch.start()
        self.addCleanup(clock_patch.stop)

    def watch(self, *events, cursor=None, seconds=5, wait=False):
        """Use a repeatable last snapshot, just like an idle event source."""
        self.calls = []
        start = self.clock.now
        self.assertTrue(events)

        def fetch(*, run, cursor, seconds):
            self.assertEqual(run, 'demo')
            self.assertGreater(seconds, 0)
            self.assertLessEqual(seconds, 40)
            self.assertLess(len(self.calls), 1000, 'busy loop')
            self.calls.append((cursor, seconds))
            if wait:
                self.clock.now += seconds
            return events[min(len(events), len(self.calls)) - 1]

        result = controller.monitor(fetch, 'demo', cursor, seconds)
        self.assertLessEqual(self.clock.now, start + seconds + 1e-9)
        self.assertEqual(result['run'], 'demo')
        self.assertEqual(result['cursor'], result['resume']['cursor'])
        return result

    def test_obsolete_conflicts_reject_every_order(self):
        from itertools import permutations
        for field, rows in [
            ('jobs', [job(), job(state='done'), job(state='waiting', version=2)]),
            ('reviews', [review(), review(status='claimed'), review(version=2)]),
        ]:
            for order in permutations(rows):
                with self.subTest(field=field, order=order):
                    result = self.watch(event('bad', **{field: order}))
                    self.assertEqual((result['reason'], result.get('code')), ('error', 'invalid_event'))
                    self.assertIsNone(result['cursor'])
                    self.assertFalse(result[field])
            result = self.watch(event('good', **{field: [rows[0], rows[-1], rows[0]]}))
            self.assertEqual(result['reason'], 'action')
            self.assertEqual(result[field][0]['version'], 2)

    def test_local_progress_until_review(self):
        events = [
            event('a', [job(state='queued')], reason='snapshot'),
            event('a?', [job(state='queued')], interruptions=[interruption('retrying')]),
            event('c', [job()], [review('earlier', 'sent')]),
            event('d', [job()], [review(), review()]),
        ]
        summary = self.watch(*events)
        self.assertEqual([c for c, _ in self.calls], [None, 'a', 'a?', 'c'])
        self.assertEqual(summary['reason'], 'action')
        self.assertEqual(summary['reviews'], [review()])
        self.assertEqual(summary['jobs'], [])
        self.assertEqual(summary['interruptions'], [])
        self.assertEqual(summary['cursor'], 'd')

    def test_wait_for_integration_even_after_all_done(self):
        done = [job(state='done')]
        first = event('a', done)
        del first['integration']
        summary = self.watch(first, event('b', done, integration={'state': 'running'}),
                             event('c', done, integration={'state': 'passed', 'log': []}))
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(summary['reason'], 'integration')
        self.assertEqual(summary['integration'], {'state': 'passed'})

    def test_bounded_heartbeat_waiting_for_integration(self):
        summary = self.watch(event('x', [job(state='done')], reason='timeout'),
                             cursor='x', seconds=102.5, wait=True)
        self.assertEqual(self.calls, [('x', 40), ('x', 40), ('x', 22.5)])
        self.assertEqual(self.clock.now, 1102.5)
        self.assertFalse(self.clock.sleeps)
        self.assertEqual(summary['reason'], 'heartbeat')
        self.assertTrue(summary['awaiting_integration'])
        self.assertEqual(summary['counts'], {'done': 1})

    def test_immediate_timeouts_are_paced(self):
        summary = self.watch(event('x', [job()], reason='timeout'), seconds=2.75)
        self.assertEqual(summary['reason'], 'heartbeat')
        self.assertFalse(summary['awaiting_integration'])
        self.assertEqual(self.clock.now, 1002.75)
        self.assertTrue(self.clock.sleeps)
        self.assertLess(len(self.calls), 20)

    def test_many_workers_against_scheduled_review_transitions(self):
        # One long-lived pause, 31 peers with ordinary progress between
        # review transitions, then recovery and a final integration result.
        peers = ['task%d' % n for n in range(31)]
        expected = [(0, 'paused')]
        for i in range(len(peers)):
            expected.extend([(12 * i + 3, 'pending'), (12 * i + 7, 'claimed')])
        expected.append((12 * len(peers), 'passed'))
        history = []

        def fetch(*, run, cursor, seconds):
            tick = len(history)
            history.append(cursor)
            self.clock.now += min(1, seconds)
            i, step = divmod(tick, 12)
            if i == len(peers):
                return event(str(tick), [job(name, 'done') for name in peers + ['build']],
                             integration={'state': 'passed'})
            jobs = [job(name, version=tick) for name in peers] + [job(state='paused')]
            stages = []
            if step >= 3:
                version = int(step >= 7) + int(step >= 10)
                status = ('pending', 'claimed', 'answered')[version]
                stages.append(dict(review(str(i), status, version), task=peers[i]))
            return event(str(tick), jobs, stages, [interruption()])

        resume = None
        for tick, status in expected:
            result = controller.monitor(fetch, 'demo', resume)
            self.assertEqual(result['cursor'], str(tick))
            self.assertEqual(len(result['interruptions']), int(tick == 0))
            observed = [r['status'] for r in result['reviews']]
            observed.extend(r['state'] for r in result['interruptions'])
            if result['integration']:
                observed.append(result['integration']['state'])
            self.assertEqual(observed, [status])
            resume = json.loads(json.dumps(result['resume']))
        self.assertEqual(history, [None] + [str(i) for i in range(12 * len(peers))])

    def test_resume_across_peer_progress(self):
        pause = job(state='paused')
        both = [pause, job('test')]
        first = self.watch(event('p', both, interruptions=[interruption()]))
        self.assertEqual(first['reason'], 'action')
        self.assertEqual(first['interruptions'][0]['name'], 'build')
        self.assertEqual(first['counts'], {'paused': 1, 'running': 1})
        resumed = self.watch(
            event('p', both, interruptions=[interruption()], reason='timeout'),
            event('q', [pause, job('test', version=2)], interruptions=[interruption()]),
            event('w', [pause, job('test', 'waiting', 3)], interruptions=[interruption()]),
            cursor=json.loads(json.dumps(first['resume'])))
        self.assertEqual([c for c, _ in self.calls], ['p', 'p', 'q'])
        self.assertEqual(resumed['jobs'], [job('test', 'waiting', 3)])
        self.assertEqual(resumed['interruptions'], [])

    def test_waiting_and_claimed_versions_are_independent(self):
        waiting = job('test', 'waiting', 2)
        claimed = dict(review('fix', 'claimed', 1), stage='correction')
        first = self.watch(event('a', [job(), waiting], [review('fix')]))
        second = self.watch(event('b', [job(), waiting], [claimed]),
                            cursor=first['resume'])
        self.assertEqual(second['reviews'], [claimed])
        self.assertEqual(second['jobs'], [])
        updated = dict(waiting, version=3)
        third = self.watch(event('c', [job(), updated], [claimed]),
                           cursor=second['resume'])
        self.assertEqual(third['jobs'], [updated])
        self.assertEqual(third['reviews'], [])
        idle = self.watch(event('d', [job(), updated], [claimed]),
                          cursor=third['resume'], seconds=1)
        self.assertEqual(idle['reason'], 'heartbeat')
        self.assertFalse(idle['jobs'] or idle['reviews'])

    def test_ignore_closed_reviews_and_old_sessions_after_handoff(self):
        rows = [review(status='answered', version=2), review(),
                review('old', session=1), review('sent', 'sent'),
                dict(review('initial'), stage='dispatch')]
        queued = dict(job(state='queued'), reason='handoff')
        manual = dict(job(state='handoff_ready', session=2), reason='handoff')
        summary = self.watch(event('a', [queued]), event('b', [job(session=2)], rows),
                             event('c', [manual], [review()]))
        self.assertEqual(summary['jobs'], [manual])
        self.assertEqual(summary['reviews'], [])
        self.assertEqual(summary['cursor'], 'c')

    def test_regressing_version_cannot_reopen_an_old_action(self):
        cases = [
            (event('a', [job(state='waiting', version=5)]),
             event('b', [job(state='waiting', version=4)])),
            (event('a', [job()], [review(status='claimed', version=2)]),
             event('b', [job()], [review()])),
            (event('a', [job()], [review(status='answered', version=2)]),
             event('b', [job()], [review()])),
        ]
        for current, stale in cases:
            with self.subTest(current=current):
                first = self.watch(current, seconds=0.1)
                result = self.watch(stale, cursor=first['resume'])
                self.assertEqual(result['reason'], 'error')
                self.assertEqual(result['code'], 'invalid_event')
                self.assertEqual(result['cursor'], 'a')
                self.assertFalse(result['reviews'] or result['jobs'])

    def test_cancelled_and_other_terminal_jobs_with_active_peers(self):
        for state in ('blocked', 'failed', 'stopped', 'cancelled'):
            with self.subTest(state=state):
                terminal = job(state=state)
                result = self.watch(event('a', [terminal, job('test')], [review()]))
                self.assertEqual(result['reason'], 'action')
                self.assertEqual(result['jobs'], [terminal])
                self.assertEqual(result['reviews'], [])

    def test_same_pause_after_recovery_is_actionable(self):
        paused = event('a', [job(state='paused')], interruptions=[interruption()] * 2)
        first = self.watch(paused)
        self.assertEqual(first['jobs'], [])
        self.assertEqual(len(first['interruptions']), 1)
        again = self.watch(event('b', [job(state='queued')], interruptions=[
            interruption('retrying')]), dict(paused, cursor='c'), cursor=first['resume'])
        self.assertEqual(again['interruptions'], first['interruptions'])

    def test_unpaired_pauses_are_still_actions(self):
        alone = self.watch(event('a', [job(state='paused')]))
        self.assertEqual(alone['jobs'], [job(state='paused')])
        peer = self.watch(event('b', [job('test')], interruptions=[interruption()]))
        self.assertEqual(peer['interruptions'], [interruption()])

    def test_bare_cursor_skips_only_replay(self):
        waiting = job(state='waiting')
        unchanged = event('opaque', [waiting], reason='timeout')
        changed = event('next', [dict(waiting, version=2)])
        result = self.watch(unchanged, changed, cursor='opaque')
        self.assertEqual(result['jobs'], changed['jobs'])
        self.assertEqual(self.watch(changed, cursor='opaque')['jobs'], changed['jobs'])
        idle = self.watch(unchanged, cursor='opaque', seconds=0)
        retry = self.watch(unchanged, changed, cursor=idle['resume'])
        self.assertEqual(retry['jobs'], changed['jobs'])

    def test_completion_and_failure_outcomes(self):
        for outcome in ('done', 'failed', 'cancelled', 'conflict'):
            with self.subTest(outcome=outcome):
                complete = event('x', [job(state='done')], integration={'state': outcome})
                result = self.watch(complete)
                self.assertEqual(result['reason'], 'integration')
                self.assertFalse(result['awaiting_integration'])
                repeat = self.watch(complete, cursor=result['resume'], seconds=1)
                self.assertEqual(repeat['reason'], 'heartbeat')

    def test_missing_progress_version_and_integration_state(self):
        running = job()
        del running['version']
        result = self.watch(event('a', [running]), event('b', [job(version=None)]),
                            event('c', [job(state='done')], integration={'state': None}))
        self.assertEqual(result['reason'], 'heartbeat')
        self.assertTrue(result['awaiting_integration'])

    def test_summary_projects_only_public_metadata(self):
        marker = 'sample detail'
        current = event('a', [job(question=marker), dict(job('test', 'waiting'),
                        reason=marker, answer=marker)],
                        [review(question=marker, evidence=marker, answer=marker)],
                        integration={'state': 'running', 'details': marker}, history=marker)
        before = json.dumps(current)
        result = self.watch(current)
        self.assertEqual(result['reason'], 'action')
        self.assertEqual(json.dumps(current), before)
        self.assertNotIn(marker, json.dumps(result))
        self.assertEqual(result['reviews'], [review()])
        self.assertEqual(result['jobs'], [job('test', 'waiting')])

    def test_incomplete_snapshot_cannot_consume_an_action(self):
        first = self.watch(event('a', [job()], [review()]))
        for fields, code in [({'truncated': True}, 'truncated'),
                             ({'reason': 'resync'}, 'resync')]:
            with self.subTest(code=code):
                partial = event('b', [job()], [review(), review('next')], **fields)
                reset = self.watch(partial, cursor=first['resume'])
                self.assertEqual((reset['reason'], reset['code']), ('resync', code))
                self.assertIsNone(reset['cursor'])
                self.assertFalse(reset['reviews'])
                complete = event('c', [job()], [review(), review('next')])
                result = self.watch(complete, cursor=reset['resume'])
                self.assertEqual(self.calls[0][0], None)
                self.assertEqual(result['reviews'], [review('next')])

    def test_reject_foreign_event_or_resume_without_adopting_data(self):
        wrong = event('foreign', [job()], [review()], run='other')
        result = self.watch(event('good', [job()]), wrong)
        self.assertEqual(result['code'], 'wrong_run')
        self.assertEqual(result['cursor'], 'good')
        self.assertNotIn('foreign', json.dumps(result))
        bad_resume = dict(result['resume'], run='other')
        rejected = self.watch(wrong, cursor=bad_resume)
        self.assertEqual(rejected['code'], 'wrong_run')
        self.assertFalse(self.calls)

    def test_invalid_events_do_not_advance_or_publish_partial_results(self):
        invalid = [None, {}, event(0), event('a', reason='other'),
                   event('a', truncated=1), event('a', [None]),
                   event('a', [job(state='waiting', version=True)]),
                   event('a', [job()], [review(), review(status='answered')]),
                   event('a', reviews=[review()], integration=[]),
                   event('a', reviews=[review()], interruptions=[{}])]
        for i, source in enumerate(invalid):
            with self.subTest(i=i):
                result = self.watch(source, cursor='safe')
                self.assertEqual((result['reason'], result['code']), ('error', 'invalid_event'))
                self.assertEqual(result['cursor'], 'safe')
                self.assertFalse(result['jobs'] or result['reviews'])

    def test_fetch_exception_is_sanitized(self):
        def broken(**kwargs):
            raise RuntimeError('sample detail')

        result = controller.monitor(broken, 'demo', 'prior')
        self.assertEqual(result['reason'], 'error')
        self.assertEqual(result['code'], 'fetch_failed')
        self.assertEqual(result['cursor'], 'prior')
        self.assertNotIn('sample detail', json.dumps(result))
        retry = self.watch(event('prior', [job(state='waiting')], reason='timeout'),
                           cursor=result['resume'], seconds=1)
        self.assertEqual(retry['reason'], 'heartbeat')

    def test_argument_validation_precedes_polling(self):
        for seconds in (-1, float('nan'), float('inf'), True, '5'):
            with self.assertRaises(ValueError):
                controller.monitor(None, 'demo', seconds=seconds)
        for cursor in (5, {'run': 'demo'}, {'run': 'demo', 'cursor': 'x', 'known': [None]},
                       {'run': 'demo', 'cursor': 'x', 'known': [['job', 3], ['job', 'a']]}):
            with self.assertRaises(ValueError):
                controller.monitor(None, 'demo', cursor=cursor)
        zero = self.watch(event('x', [job()]), seconds=0)
        self.assertEqual(zero['reason'], 'heartbeat')
        self.assertEqual(self.calls, [])


def usage(response_id, kind='monitor', **updates):
    row = dict(response_id=response_id, input_tokens=100, cached_input_tokens=80,
               cache_write_input_tokens=0, output_tokens=4, kind=kind)
    row.update(updates)
    return row


class UsageTests(unittest.TestCase):
    def test_cold_start_and_mixed_stay_separate(self):
        rows = [
            usage('a', cached_input_tokens=0, cache_write_input_tokens=100, duration_ms=120),
            usage('b', duration_ms=0),
            usage('c', 'mixed', output_tokens=42),
            usage('d', 'review', duration_ms=90),
        ]
        summary = controller.aggregate_usage(iter(rows))
        kinds = summary['by_kind']
        self.assertEqual(kinds['monitor'], dict(
            responses=2, input_tokens=200, cached_input_tokens=80,
            uncached_input_tokens=120, cache_write_input_tokens=100,
            output_tokens=8, duration_ms=120, timed_responses=2))
        self.assertEqual(kinds['mixed']['output_tokens'], 42)
        self.assertEqual(kinds['mixed']['timed_responses'], 0)
        self.assertEqual(kinds['review']['responses'], 1)
        self.assertEqual(kinds['other']['responses'], 0)
        self.assertEqual(summary['total']['responses'], 4)
        self.assertEqual(summary['total']['input_tokens'], 400)
        self.assertEqual(summary['total']['duration_ms'], 210)

    def test_first_valid_id_wins_across_kinds(self):
        rows = [usage('a', output_tokens=-1), usage('a', 'mixed'), usage('a'),
                usage('a', 'mixed'), usage('b', 'other')]
        result = controller.aggregate_usage(rows)
        self.assertEqual(result['duplicates'], 2)
        self.assertEqual(result['invalid'], 1)
        self.assertEqual(result['total']['responses'], 2)
        self.assertEqual(result['by_kind']['monitor']['responses'], 0)

    def test_invalid_usage_is_skipped_and_counted(self):
        rows = [None, [], {}, usage('  '), usage(1), usage('a', 'unknown'),
                usage('b', []), usage('c', cached_input_tokens=101),
                usage('d', cache_write_input_tokens=21), usage('e', duration_ms=-1),
                usage('f', duration_ms=True), usage('g', duration_ms=float('nan'))]
        for field in ('input_tokens', 'cached_input_tokens',
                      'cache_write_input_tokens', 'output_tokens'):
            missing = usage('h')
            del missing[field]
            rows.append(missing)
            rows.extend(usage('i', **{field: n}) for n in (-1, True, 1.0, None, '3'))
        result = controller.aggregate_usage(rows)
        self.assertEqual(result['invalid'], len(rows))
        self.assertEqual(result['duplicates'], 0)
        self.assertEqual(result['total']['responses'], 0)
        self.assertEqual(result['by_kind'], controller.aggregate_usage([])['by_kind'])

    def test_stream_can_reuse_one_row_and_omit_extraneous_fields(self):
        marker = 'discarded'
        row = usage(marker, annotation=marker)

        def stream():
            yield row
            row.update(response_id='second', kind='other')
            yield row

        result = controller.aggregate_usage(stream())
        self.assertNotIn(marker, json.dumps(result))
        self.assertEqual(result['by_kind']['monitor']['responses'], 1)
        self.assertEqual(result['by_kind']['other']['responses'], 1)
