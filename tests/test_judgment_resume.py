"""Explicit same-thread resume chains aggregate one Pirten verdict per thread."""
import json
import unittest

from relay import judgment
from tests.test_judgment import JudgmentFixture, STAMP, sample

THREAD = 'aaaaaaaa-1111-4111-8111-111111111111'


class ResumeJudgment(JudgmentFixture):
    def discover(self):
        with self.db.tx() as sql:
            judgment.discover(sql, self.now)

    def checks(self):
        with self.db.tx() as sql:
            rows = sql.execute("""SELECT session_id,ended_at,minute,expected,state,checked_at
                FROM judgment_checks ORDER BY session_id""").fetchall()
        return {row['session_id']: dict(row) for row in rows}

    def add_successes(self, sid, count, minute=STAMP):
        """Insert count successful formal text HTTP 200 requests for one session."""
        last = (minute + 43) * 10 ** 9
        with self.db.tx() as sql:
            for i in range(count):
                stamp = last - (count - 1 - i) * 10 ** 9
                sql.execute("""INSERT INTO ledger_requests (session_id,ordinal,request_id,source_id,
                       sent,delivered,upstream_status,started_at,ended_at,terminal,meta)
                       VALUES (?,?,?,?,1,1,200,?,?,?,?)""",
                       (sid, i + 1, sid + str(i), sid + str(i), stamp - 100, stamp,
                        'complete', json.dumps(dict(provider='text'))))

    def attempts(self, counts, minutes=None, resume=True):
        """Create counted attempts in one run/task, optionally as a resume chain."""
        run = self.submit()
        sids = []
        for i, count in enumerate(counts):
            key = self.db.claim()
            self.assertEqual(key, (run, 'A'))
            sid = self.db.ledger.current_session(*key)['session_id']
            self.add_successes(sid, count, (minutes or [STAMP] * len(counts))[i])
            self.db.finish(key, 'queued' if i < len(counts) - 1 else 'handoff_ready', 'handoff')
            with self.db.tx() as sql:
                sql.execute('UPDATE ledger_sessions SET ended_at=? WHERE session_id=?',
                            ((self.now - 1) * 10 ** 9, sid))
                if resume:
                    meta = {'resume_from': sids[-1]} if i else {}
                    sql.execute('UPDATE ledger_sessions SET thread_id=?,meta=? WHERE session_id=?',
                                (THREAD, json.dumps(meta), sid))
            sids.append(sid)
        return sids

    def test_two_segment_chain_is_one_sample_at_tail(self):
        sids = self.attempts([3, 4])
        self.discover()
        checks = self.checks()
        self.assertEqual(set(checks), {sids[1]})
        row = checks[sids[1]]
        self.assertEqual((row['minute'], row['expected'], row['state']),
                         (STAMP, 6, 'pending'))
        self.assertIsNone(self.grade(sids[0]))
        self.assertEqual(self.view()['judgment_pending'], 1)

        self.rows = [sample(turns=6)]
        self.tick(300)
        self.assertEqual(self.grade(sids[1])['state'], 'passed')
        self.assertEqual(self.grade(sids[1])['match'], 'minute_turns')
        self.assertEqual(len(self.db.ledger.judgments()), 1)
        self.assertEqual(self.db.ledger.judgments()[0]['session_id'], sids[1])
        self.assertEqual(self.db.ledger.session(sids[1])['platform_status'], 'passed')
        self.assertEqual(self.db.ledger.session(sids[0])['platform_status'], '')

    def test_three_segment_chain_uses_the_whole_chain(self):
        sids = self.attempts([2, 3, 5])
        self.discover()
        checks = self.checks()
        self.assertEqual(set(checks), {sids[2]})
        self.assertEqual((checks[sids[2]]['minute'], checks[sids[2]]['expected']),
                         (STAMP, 9))

    def test_failed_first_assessment_has_no_separate_verdict_or_reply(self):
        prior, tail = self.attempts([1, 17])
        with self.db.tx() as sql:
            sql.execute("UPDATE ledger_sessions SET state='blocked',reason='upstream_error' WHERE session_id=?", (prior,))
            sql.execute("""UPDATE ledger_requests SET terminal='error',upstream_status=400,delivered=0,
                        meta=? WHERE session_id=?""", (json.dumps(dict(provider='text',phase='assessment')),prior))
        self.discover()
        checks = self.checks()
        self.assertEqual(set(checks), {tail})
        self.assertEqual(checks[tail]['expected'], 16)
        self.rows = [sample(turns=16)]
        self.tick(300)
        self.assertEqual(self.grade(tail)['state'], 'passed')
        self.assertIsNone(self.grade(prior))

    def test_tail_minute_comes_from_the_last_segment(self):
        # Give the first segment a later success minute on purpose: the rule
        # names the final segment's last success, not the chain's global max.
        sids = self.attempts([3, 4], minutes=[STAMP + 60, STAMP])
        self.discover()
        self.assertEqual(self.checks()[sids[1]]['minute'], STAMP)

    def test_repeated_discover_does_not_duplicate_or_reset_the_sample(self):
        sids = self.attempts([3, 4])
        self.discover()
        first = self.checks()
        self.discover()
        self.assertEqual(self.checks(), first)
        self.rows = [sample(turns=6)]
        self.tick(300)
        self.assertEqual(self.grade(sids[1])['state'], 'passed')
        self.discover()
        after = self.checks()
        self.assertEqual(set(after), {sids[1]})
        self.assertEqual(after[sids[1]]['state'], 'passed')
        self.assertEqual(self.view()['judgment_pending'], 0)

    def test_wrong_resume_id_falls_back_to_independent_sessions(self):
        sids = self.attempts([3, 4])
        with self.db.tx() as sql:
            sql.execute('UPDATE ledger_sessions SET meta=? WHERE session_id=?',
                        (json.dumps({'resume_from': 'ses-not-a-session'}), sids[1]))
        self.discover()
        checks = self.checks()
        self.assertEqual(set(checks), set(sids))
        self.assertEqual((checks[sids[0]]['expected'], checks[sids[1]]['expected']), (2, 3))

    def test_wrong_thread_is_not_a_chain(self):
        sids = self.attempts([3, 4])
        with self.db.tx() as sql:
            sql.execute('UPDATE ledger_sessions SET thread_id=? WHERE session_id=?',
                        ('bbbbbbbb-2222-4222-8222-222222222222', sids[1]))
        self.discover()
        checks = self.checks()
        self.assertEqual(set(checks), set(sids))
        self.assertEqual(checks[sids[1]]['expected'], 3)

    def test_gapped_ordinal_is_not_a_chain(self):
        sids = self.attempts([3, 4])
        with self.db.tx() as sql:
            sql.execute('UPDATE ledger_sessions SET ordinal=3 WHERE session_id=?', (sids[1],))
        self.discover()
        checks = self.checks()
        self.assertEqual(set(checks), set(sids))
        self.assertEqual(checks[sids[1]]['expected'], 3)

    def test_disagreeing_predecessor_is_not_a_chain(self):
        sids = self.attempts([3, 4])
        with self.db.tx() as sql:
            sql.execute('UPDATE ledger_sessions SET predecessor_id=? WHERE session_id=?',
                        ('ses-unrelated', sids[1]))
        self.discover()
        checks = self.checks()
        self.assertEqual(set(checks), set(sids))
        self.assertEqual(checks[sids[0]]['expected'], 2)

    def test_wrong_run_or_task_is_not_a_chain(self):
        sids = self.attempts([3, 4])
        with self.db.tx() as sql:
            sql.execute("UPDATE ledger_sessions SET task='B' WHERE session_id=?", (sids[1],))
        self.discover()
        checks = self.checks()
        self.assertEqual(set(checks), set(sids))
        self.assertEqual(checks[sids[1]]['expected'], 3)

    def test_invalid_meta_does_not_merge(self):
        sids = self.attempts([3, 4])
        with self.db.tx() as sql:
            sql.execute('UPDATE ledger_sessions SET meta=? WHERE session_id=?',
                        ('{not json', sids[1]))
        self.discover()
        self.assertEqual(set(self.checks()), set(sids))

    def test_missing_predecessor_before_discovery_does_not_merge(self):
        sids = self.attempts([3, 4])
        with self.db.tx() as sql:
            sql.execute('DELETE FROM ledger_sessions WHERE session_id=?', (sids[0],))
        self.discover()
        checks = self.checks()
        self.assertEqual(set(checks), {sids[1]})
        self.assertEqual(checks[sids[1]]['expected'], 3)

    def test_settled_third_segment_stays_settled_after_restart(self):
        sids = self.attempts([2, 3, 4])
        self.rows = [sample(turns=8)]
        self.tick(300)
        self.assertEqual(self.grade(sids[2])['state'], 'passed')
        self.discover()
        self.assertEqual(set(self.checks()), {sids[2]})
        self.assertEqual(self.view()['judgment_pending'], 0)
        self.assertEqual(len(self.db.ledger.judgments()), 1)

    def test_unsent_third_segment_preserves_previous_sample(self):
        sids = self.attempts([2, 3, 0])
        self.discover()
        result = self.checks()
        self.assertEqual(set(result), {sids[1]})
        self.assertEqual(result[sids[1]]['expected'], 4)

    def test_new_segment_with_zero_success_is_not_merged(self):
        sids = self.attempts([3, 0])
        self.discover()
        checks = self.checks()
        self.assertEqual(set(checks), {sids[0]})
        self.assertEqual(checks[sids[0]]['expected'], 2)
        self.assertEqual(self.view()['judgment_pending'], 1)

    def test_old_waiting_entries_leave_the_queue_when_the_chain_forms(self):
        sids = self.attempts([3, 4])
        # First discover sees an ordinary pair (the explicit link is missing),
        # so both old-style independent queue entries exist.
        with self.db.tx() as sql:
            sql.execute('UPDATE ledger_sessions SET meta=? WHERE session_id=?', ('{}', sids[1]))
        self.discover()
        self.assertEqual(set(self.checks()), set(sids))

        with self.db.tx() as sql:
            sql.execute('UPDATE ledger_sessions SET meta=? WHERE session_id=?',
                        (json.dumps({'resume_from': sids[0]}), sids[1]))
        self.discover()
        checks = self.checks()
        self.assertEqual(set(checks), {sids[1]})
        self.assertEqual(checks[sids[1]]['expected'], 6)

    def test_terminal_history_is_never_deleted(self):
        sids = self.attempts([3, 4])
        with self.db.tx() as sql:
            sql.execute('UPDATE ledger_sessions SET meta=? WHERE session_id=?', ('{}', sids[1]))
        self.discover()
        with self.db.tx() as sql:
            sql.execute("UPDATE judgment_checks SET state='passed' WHERE session_id=?",
                        (sids[0],))
        with self.db.tx() as sql:
            sql.execute('UPDATE ledger_sessions SET meta=? WHERE session_id=?',
                        (json.dumps({'resume_from': sids[0]}), sids[1]))
        self.discover()
        checks = self.checks()
        self.assertIn(sids[0], checks)
        self.assertEqual(checks[sids[0]]['state'], 'passed')
        self.assertEqual(checks[sids[1]]['expected'], 6)

    def test_ordinary_handoff_without_marker_stays_independent(self):
        sids = self.attempts([3, 4], resume=False)
        first = self.db.ledger.session(sids[0])
        second = self.db.ledger.session(sids[1])
        self.assertEqual(second['predecessor_id'], first['session_id'])
        self.assertIsNone(second['thread_id'])
        self.assertEqual(second['meta'], '{}')
        self.discover()
        checks = self.checks()
        self.assertEqual(set(checks), set(sids))
        self.assertEqual((checks[sids[0]]['expected'], checks[sids[1]]['expected']), (2, 3))

    def test_unreceived_response_not_in_resumed_context(self):
        head, tail = self.attempts([4, 6])
        self.discover()
        self.assertEqual(self.checks()[tail]['expected'], 9)
        with self.db.tx() as sql:
            sql.execute("UPDATE ledger_requests SET delivered=0 WHERE session_id=? AND ordinal=4",
                        (head,))
        self.rows = [sample(turns=8)]
        self.tick(300)
        self.assertEqual(self.grade(tail)['state'], 'passed')
        self.assertEqual(self.checks()[tail]['expected'], 8)
        self.assertEqual(len(self.db.ledger.requests(head)), 4)

    def settled_single(self):
        sid, = self.attempts([6])
        with self.db.tx() as sql:
            sql.execute("UPDATE ledger_sessions SET state='done' WHERE session_id=?", (sid,))
            sql.execute("""UPDATE ledger_requests SET usage_verified=1,has_output=1,local_status=200,
                        turn_id=CASE WHEN ordinal=1 THEN 'first' WHEN ordinal<6 THEN 'work' ELSE 'finish' END,
                        reasoning_tokens=CASE WHEN ordinal<6 THEN 7 ELSE 0 END,
                        started_at=started_at-CASE WHEN ordinal<6 THEN 60000000000 ELSE 0 END,
                        ended_at=ended_at-CASE WHEN ordinal<6 THEN 60000000000 ELSE 0 END
                        WHERE session_id=?""", (sid,))
        self.rows = [sample(turns=4, settled_at=STAMP-60, phase='cooling')]
        return sid

    def test_adjacent_minute_is_a_hint_only_until_matched(self):
        sid = self.settled_single()
        exact = self.rows[0]
        row = dict(exact, recorded_at=STAMP-60)
        self.rows = [row]
        self.tick(300)
        self.assertEqual(self.grade(sid)['state'], 'unmatched')
        self.assertEqual(self.grade(sid)['candidate'], dict(recorded_at=STAMP-60, replies=4, expected=5))
        for rows in ([row, row], [dict(row, user_turns=4)], [dict(row, assistant_turns=3)]):
            self.rows = rows
            self.tick(300)
            self.assertNotIn('candidate', self.grade(sid))
        self.assertFalse(self.db.ledger.judgments())
        self.rows = [exact]
        self.tick(300)
        self.assertEqual(self.grade(sid)['state'], 'passed')
        self.assertNotIn('candidate', self.grade(sid))

    def test_single_verified_post_review_reply_after_settlement(self):
        sid = self.settled_single()
        self.tick(300)
        grade = self.grade(sid)
        self.assertEqual((grade['state'], grade['match'], grade['assistant_turns']),
                         ('passed', 'settlement_turns', 4))
        self.assertEqual(self.checks()[sid]['expected'], 5)
        self.tick(61, True)
        self.assertEqual(len(self.db.ledger.judgments()), 1)

    def test_single_requires_unambiguous_thread_and_complete_evidence(self):
        sid = self.settled_single()
        self.discover()
        with self.db.tx() as sql:
            item = self.rows[0]
            check = sql.execute('SELECT * FROM judgment_checks WHERE session_id=?', (sid,)).fetchone()
            for field, value in [('user_turns', 2), ('assistant_turns', 3), ('settled_at', STAMP-120)]:
                self.assertFalse(judgment._matches_settled_input(sql, check, dict(item, **{field: value})))
            for table, updates in [
                ('ledger_sessions', ["thread_id=NULL", "predecessor_id='missing'", "ordinal=2",
                                     "meta='bad'", "meta='[]'", "meta='{\"resume_from\":null}'",
                                     "state='blocked'"]),
                ('ledger_requests', ["turn_id='work'", 'local_status=400', 'delivered=0',
                                     'reasoning_tokens=NULL', 'reasoning_tokens=1', 'usage_verified=0']),
            ]:
                for update in updates:
                    with self.subTest(update=update):
                        sql.execute('SAVEPOINT partial')
                        where = ' AND ordinal=6' if table == 'ledger_requests' else ''
                        sql.execute(f'UPDATE {table} SET {update} WHERE session_id=?{where}', (sid,))
                        self.assertFalse(judgment._matches_settled_input(sql, check, item))
                        sql.execute('ROLLBACK TO partial')
                        sql.execute('RELEASE partial')

    def test_single_cannot_reuse_another_sessions_thread(self):
        self.settled_single()
        self.attempts([2], [STAMP-120])
        self.tick(300)
        self.assertFalse(self.db.ledger.judgments())

    def test_single_rejects_duplicate_candidates(self):
        sid = self.settled_single()
        self.rows *= 2
        self.tick(300)
        self.assertEqual(self.grade(sid)['state'], 'ambiguous')
        self.rows = self.rows[:1]
        self.seed(turns=7)
        self.tick(300)
        self.assertEqual(self.grade(sid)['state'], 'ambiguous')
        self.assertFalse(self.db.ledger.judgments())

    def settled_chain(self):
        head, tail = self.attempts([3, 5], [STAMP-120, STAMP])
        with self.db.tx() as sql:
            sql.execute("""UPDATE ledger_requests SET usage_verified=1,has_output=1,
                    turn_id='turn-1',reasoning_tokens=10 WHERE session_id=?""", (head,))
            sql.execute("""UPDATE ledger_requests SET usage_verified=1,has_output=1,
                    turn_id=CASE WHEN ordinal<=3 THEN 'turn-2' ELSE 'turn-3' END,
                    reasoning_tokens=CASE WHEN ordinal<=3 THEN 10 ELSE 0 END,
                    ended_at=ended_at-CASE WHEN ordinal<=3 THEN 60000000000 ELSE 0 END,
                    started_at=started_at-CASE WHEN ordinal<=3 THEN 60000000000 ELSE 0 END
                    WHERE session_id=?""", (tail,))
        self.rows = [sample(turns=5, settled_at=STAMP-60, phase='check')]
        return tail

    def test_settled_input_requires_two_times_and_both_counts(self):
        tail = self.settled_chain()
        self.tick(300)
        self.assertEqual(self.grade(tail)['match'], 'settlement_turns')
        self.assertEqual(self.grade(tail)['assistant_turns'], 5)
        self.assertEqual(self.grade(tail)['user_turns'], 3)
        self.assertEqual(self.grade(tail)['phase'], 'check')
        self.assertEqual(self.grade(tail)['state'], 'passed')
        self.discover()
        self.tick(61,True)
        self.assertEqual(len(self.db.ledger.judgments()), 1)
        self.assertEqual(self.view()['judgment_pending'], 0)

    def test_wrong_turns_dates_or_visible_collision_never_match(self):
        tail = self.settled_chain()
        item = self.rows[0]
        for rows in [[dict(item,user_turns=2)], [dict(item,assistant_turns=4)],
                     [dict(item,settled_at=STAMP-120)], [dict(item,settled_at=None)],
                     [dict(item,recorded_at=STAMP+60)], [item,item], [item,sample(turns=12)]]:
            self.rows = rows
            self.tick(300)
            self.assertIsNone(self.grade(tail)['match'])
        self.assertFalse(self.db.ledger.judgments())

    def test_settlement_is_not_enough_if_one_more_local_candidate(self):
        tail = self.settled_chain()
        other = self.seed(turns=5)
        self.tick(300)
        self.assertEqual(self.grade(other)['state'], 'ambiguous')
        self.assertEqual(self.grade(tail)['state'], 'ambiguous')
        self.assertIsNone(self.grade(tail)['match'])
        self.assertFalse(self.db.ledger.judgments())

    def test_missing_usage_or_another_reasoning_reply_prevents_match(self):
        tail = self.settled_chain()
        for reasoning,verified in ((None,1),(0,0),(1,1)):
            with self.db.tx() as sql:
                sql.execute("""UPDATE ledger_requests SET reasoning_tokens=?,usage_verified=?
                             WHERE session_id=? AND ordinal=4""",(reasoning,verified,tail))
            self.tick(300)
            self.assertIsNone(self.grade(tail)['match'])
        self.assertFalse(self.db.ledger.judgments())

    def test_chain_sample_collision_is_still_ambiguous(self):
        sids = self.attempts([3, 4])
        other = self.seed(turns=6)  # same minute/turns as the chain sample
        self.discover()
        checks = self.checks()
        self.assertEqual(set(checks), {sids[1], other})
        self.assertEqual(checks[sids[1]]['expected'], 6)
        self.assertEqual(checks[other]['expected'], 6)
        self.rows = [sample(turns=6)]
        self.tick(300)
        self.assertEqual(self.grade(sids[1])['state'], 'ambiguous')
        self.assertEqual(self.grade(other)['state'], 'ambiguous')
        self.assertFalse(self.db.ledger.judgments())


if __name__ == '__main__':
    unittest.main()
