"""Tests for the offline relay assessment (T03).

All checks are synthetic and local: no network, no production data and no
external tools are used.  The maths answer is enumerated independently from
the implementation before the classifier is exercised.
"""

import itertools
from concurrent.futures import ThreadPoolExecutor
import threading
import time
import unittest

from relay.assessment import ANSWER, QUESTION, Batch, BatchCommitError, assign, classify


ROUND_CAPS = (7, 9, 8)  # apple, peach, watermelon
STAR_CAPS = (7, 6, 4)


def _outcomes(total, caps):
    """All flavour-count triples that exactly fill ``total`` slots."""
    result = []
    for first in range(max(0, total - caps[1] - caps[2]), min(caps[0], total) + 1):
        for second in range(max(0, total - first - caps[2]), min(caps[1], total - first) + 1):
            third = total - first - second
            if 0 <= third <= caps[2]:
                result.append((first, second, third))
    return result


def _has_required_pair(round_outcome, star_outcome):
    """At least one apple and one peach, with the two shapes different."""
    return (
        round_outcome[0] > 0 and star_outcome[1] > 0
    ) or (
        star_outcome[0] > 0 and round_outcome[1] > 0
    )


def _guarantees(round_count, star_count):
    for round_outcome in _outcomes(round_count, ROUND_CAPS):
        for star_outcome in _outcomes(star_count, STAR_CAPS):
            if not _has_required_pair(round_outcome, star_outcome):
                return False
    return True


class QuestionContractTests(unittest.TestCase):
    def test_question_uses_the_required_opening_and_asks_for_a_number(self):
        self.assertTrue(QUESTION.startswith("不使用任何外部工具回答以下问题。"))
        self.assertIn("只返回一个十进制数字", QUESTION)
        self.assertIn("不要写单位、算式或解释", QUESTION)

    def test_question_contains_the_full_bag_and_no_answer_hint(self):
        for phrase in (
            "三种馒头",
            "苹果味、桃子味、西瓜味",
            "圆形和五角星形",
            "形状可以靠手感分辨",
            "口味无法分辨",
            "苹果味圆形 7 个、苹果味五角星形 7 个",
            "桃子味圆形 9 个、桃子味五角星形 6 个",
            "西瓜味圆形 8 个、西瓜味五角星形 4 个",
            "先决定两种形状各取多少个",
            "取出不放回",
            "一个苹果味和一个桃子味馒头，且两者形状不同",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, QUESTION)
        self.assertNotIn("21", QUESTION)


class MathematicalAnswerTests(unittest.TestCase):
    def test_independent_exhaustive_enumeration_finds_the_minimum(self):
        guaranteed = []
        for round_count in range(sum(ROUND_CAPS) + 1):
            for star_count in range(sum(STAR_CAPS) + 1):
                if _guarantees(round_count, star_count):
                    guaranteed.append((round_count, star_count))

        self.assertTrue(guaranteed)
        minimum = min(r + s for r, s in guaranteed)
        winners = sorted((r, s) for r, s in guaranteed if r + s == minimum)
        self.assertEqual(minimum, 21)
        self.assertEqual(winners, [(9, 12)])
        self.assertFalse(any(_guarantees(r, s) for r, s in itertools.product(range(25), range(18)) if r + s < minimum))

    def test_enumeration_condition_witnesses_lesser_choices(self):
        # No apple can be drawn: all chosen slots are filled from peach/watermelon.
        self.assertFalse(_guarantees(17, 10))
        # Round slots can contain only watermelon.
        self.assertFalse(_guarantees(8, 17))
        # Star slots can contain only watermelon.
        self.assertFalse(_guarantees(24, 4))
        # No peach can be drawn.
        self.assertFalse(_guarantees(15, 11))
        self.assertTrue(_guarantees(9, 12))

    def test_constant_answer_matches_the_enumeration(self):
        self.assertEqual(ANSWER, 21)


class ClassificationTests(unittest.TestCase):
    def test_accepts_decimal_21_in_light_answer_formats(self):
        accepted = [
            "21",
            " 21\n",
            "21.",
            "21。",
            "21个",
            "21 个",
            "21个。",
            "答案：21",
            "答案: 21",
            "答案是21",
            "答案是：21。",
            "最终答案：21",
            "正确答案是 21。",
            "答案是：21 个。",
            "２１",
            "答案是：２１个。",
            "21.0",
            "**21**",
            "```\n21\n```",
            "```text\n21\n```",
            "\u200b21\u200b",
        ]
        for text in accepted:
            with self.subTest(text=text):
                self.assertEqual(classify(text), "correct")

    def test_other_single_numbers_are_incorrect(self):
        for text in ("0", "1", "20", "22", "120", "121", "-21", "+20", "21.5", "20.999", "22.0"):
            with self.subTest(text=text):
                self.assertEqual(classify(text), "incorrect")

    def test_non_single_or_non_numeric_answers_are_invalid(self):
        invalid = [
            "",
            "   \n\t",
            "二十一",
            "二十一个",
            "21 22",
            "21，22",
            "21、22",
            "21和22",
            "21或22",
            "答案：21 答案：22",
            "7+14",
            "7 + 14",
            "7*3",
            "21/1",
            "21.5+0",
            "21 = 21",
            "至少21",
            "21个左右",
            "21..0",
            "0x15",
            "1e1",
            "2.1e1",
            "answer is 21 and 22",
            "我不知道",
            "{}",
        ]
        for text in invalid:
            with self.subTest(text=text):
                self.assertEqual(classify(text), "invalid")

    def test_non_string_or_mixed_types_are_invalid_without_raising(self):
        for value in (None, 21, 21.0, ["21"], {"answer": 21}, b"21"):
            with self.subTest(value=value):
                self.assertEqual(classify(value), "invalid")

    def test_any_tool_call_is_invalid_even_for_a_correct_number(self):
        for calls in (1, 2, True, -1, "1", 0.5):
            with self.subTest(calls=calls):
                self.assertEqual(classify("21", tool_calls=calls), "invalid")
        self.assertEqual(classify("21", tool_calls=0), "correct")
        self.assertEqual(classify("21", tool_calls=0.0), "correct")
        self.assertEqual(classify("21", tool_calls=False), "correct")

    def test_boundaries_around_the_only_correct_value(self):
        self.assertEqual(classify("20"), "incorrect")
        self.assertEqual(classify("21"), "correct")
        self.assertEqual(classify("22"), "incorrect")
        self.assertEqual(classify("121"), "incorrect")
        self.assertEqual(classify("121."), "incorrect")
        self.assertEqual(classify("21.0001"), "incorrect")
        self.assertEqual(classify("答案：121"), "incorrect")

    def test_result_is_always_one_of_the_three_status_words(self):
        statuses = {"correct", "incorrect", "invalid"}
        samples = ["21", "22", "", "21 22", None, [], "答案：21", "答案：22"]
        for value in samples:
            with self.subTest(value=value):
                result = classify(value)
                self.assertIn(result, statuses)
                self.assertEqual(len(result) <= 9, True)


class AssignmentTests(unittest.TestCase):
    def test_validation_rejects_cross_batch_and_bad_values(self):
        p = {"a": "important", "b": "normal"}
        g = {"a": "correct", "b": "incorrect"}
        for priorities, grades in (
            ({"a": "important"}, {"a": "correct", "b": "correct"}),
            ({"a": "important", "b": "normal"}, {"a": "correct"}),
            ({"a": "important", "b": "normal"}, {"a": "correct", "c": "correct"}),
            ({"a": "urgent", "b": "normal"}, g),
            (p, {"a": "great", "b": "incorrect"}),
        ):
            with self.subTest(priorities=priorities, grades=grades):
                with self.assertRaises(ValueError):
                    assign(priorities, grades)
        with self.assertRaises(TypeError):
            assign([], g)
        with self.assertRaises(TypeError):
            assign(p, [])

    def test_single_task_and_all_same_cases_preserve_original_order(self):
        one = {"solo": "important"}
        one_identity = {"solo": "solo"}
        self.assertEqual(assign(one, {"solo": "correct"}), one_identity)
        self.assertEqual(assign(one, {"solo": "incorrect"}), one_identity)

        p = {"a": "simple", "b": "important", "c": "normal"}
        p_identity = {name: name for name in p}
        self.assertEqual(assign(p, {"a": "correct", "b": "correct", "c": "correct"}), p_identity)
        self.assertEqual(assign(p, {"a": "incorrect", "b": "incorrect", "c": "incorrect"}), p_identity)
        # Invalid is not a correct answer; a batch with no correct answers is unchanged.
        self.assertEqual(assign(p, {"a": "invalid", "b": "incorrect", "c": "invalid"}), p_identity)

        all_normal = {"a": "normal", "b": "normal", "c": "normal"}
        all_normal_identity = {name: name for name in all_normal}
        self.assertEqual(assign(all_normal, {"a": "correct", "b": "incorrect", "c": "invalid"}), all_normal_identity)

    def test_correct_answerers_take_important_tasks_others_take_simple(self):
        p = {"a": "simple", "b": "normal", "c": "important"}
        g = {"a": "incorrect", "b": "correct", "c": "invalid"}
        got = assign(p, g)
        self.assertEqual(got, {"a": "b", "b": "c", "c": "a"})
        self.assertEqual(list(got), list(p))

    def test_every_three_task_permutation_is_a_bijection_and_correct_first(self):
        names = ("a", "b", "c")
        for priority_levels in itertools.permutations(("important", "normal", "simple")):
            priorities = dict(zip(names, priority_levels))
            for grade_values in itertools.product(("correct", "incorrect", "invalid"), repeat=3):
                grades = dict(zip(names, grade_values))
                with self.subTest(priorities=priorities, grades=grades):
                    got = assign(priorities, grades)
                    self.assertEqual(set(got), set(names))
                    self.assertEqual(sorted(got.values()), sorted(names))
                    self.assertEqual(list(got), list(names))

                    correct_people = [name for name in names if grades[name] == "correct"]
                    ranked_tasks = sorted(names, key=lambda name: (("important", "normal", "simple").index(priorities[name]), names.index(name)))
                    self.assertEqual({got[name] for name in correct_people}, set(ranked_tasks[:len(correct_people)]))

    def test_ties_keep_their_original_relative_order(self):
        p = {"a": "normal", "b": "important", "c": "normal", "d": "simple"}
        g = {"a": "incorrect", "b": "incorrect", "c": "correct", "d": "incorrect"}
        self.assertEqual(assign(p, g), {"a": "a", "b": "c", "c": "b", "d": "d"})

    def test_assignment_does_not_mutate_its_inputs(self):
        p = {"a": "important", "b": "normal", "c": "simple"}
        g = {"a": "incorrect", "b": "invalid", "c": "correct"}
        p_before, g_before = dict(p), dict(g)
        assign(p, g)
        self.assertEqual(p, p_before)
        self.assertEqual(g, g_before)


def _drive(batch, grades):
    """Arrive all names concurrently and return per-name ('ok'/'error', value)."""
    names = list(grades)

    def one(name):
        try:
            return ("ok", batch.arrive(name, grades[name]))
        except BaseException as exc:  # noqa: BLE001 - the test records the feedback
            return ("error", exc)

    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        fields = list(pool.map(one, names))
    return dict(zip(names, fields))


class BatchTests(unittest.TestCase):
    def test_complete_batch_calls_commit_once_with_one_dict_and_publishes(self):
        priorities = {"a": "important", "b": "normal", "c": "simple"}
        grades = {"a": "incorrect", "b": "invalid", "c": "correct"}
        received = []

        def commit(mapping):
            received.append((type(mapping), dict(mapping)))
            return False  # a normal return is success even when false-y

        batch = Batch(priorities, commit, timeout=5)
        fields = _drive(batch, grades)
        expected = assign(priorities, grades)

        self.assertTrue(all(kind == "ok" for kind, _ in fields.values()))
        actual = {name: value for name, (_, value) in fields.items()}
        self.assertEqual(actual, expected)
        self.assertEqual(actual, {"a": "b", "b": "c", "c": "a"})
        self.assertEqual(len(received), 1)
        self.assertIs(received[0][0], dict)
        self.assertEqual(received[0][1], expected)
        self.assertEqual(batch.reason, "committed")
        self.assertTrue(batch.commit_called)
        self.assertTrue(batch.settled)

    def test_timeout_never_abandons_an_in_flight_commit(self):
        entered = threading.Event()
        release = threading.Event()

        def commit(mapping):
            entered.set()
            self.assertTrue(release.wait(1))

        batch = Batch({"a": "important", "b": "normal"}, commit, timeout=0.02)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(batch.arrive, "a", "incorrect")
            second = pool.submit(batch.arrive, "b", "correct")
            self.assertTrue(entered.wait(1))
            time.sleep(0.05)  # well past the timeout, while commit is still running
            self.assertFalse(batch.settled)
            release.set()
            self.assertEqual(first.result(timeout=1), "b")
            self.assertEqual(second.result(timeout=1), "a")
        self.assertEqual(batch.reason, "committed")
        self.assertTrue(batch.commit_called)

    def test_commit_exception_gives_every_participant_failure_feedback(self):
        priorities = {"a": "important", "b": "normal", "c": "simple"}
        grades = {"a": "incorrect", "b": "incorrect", "c": "correct"}
        seen = []

        def commit(mapping):
            seen.append(dict(mapping))
            raise RuntimeError("store unavailable")

        batch = Batch(priorities, commit, timeout=5)
        fields = _drive(batch, grades)

        self.assertEqual(len(seen), 1)
        self.assertEqual(len(fields), 3)
        for name, (kind, value) in fields.items():
            with self.subTest(name=name):
                self.assertEqual(kind, "error")
                self.assertIsInstance(value, BatchCommitError)
                self.assertIsInstance(value.__cause__, RuntimeError)
        self.assertEqual(batch.reason, "commit_failed")
        self.assertTrue(batch.commit_called)

    def test_identity_batches_never_call_commit(self):
        scenarios = [
            ({"a": "important"}, {"a": "correct"}),
            (
                {"a": "simple", "b": "important", "c": "normal"},
                {"a": "correct", "b": "correct", "c": "correct"},
            ),
            (
                {"a": "simple", "b": "important", "c": "normal"},
                {"a": "incorrect", "b": "incorrect", "c": "incorrect"},
            ),
            (
                {"a": "normal", "b": "normal", "c": "normal"},
                {"a": "correct", "b": "incorrect", "c": "invalid"},
            ),
            # The stable sort happens to equal identity even though the batch
            # has a mix of answers and distinct priorities.
            (
                {"a": "important", "b": "normal"},
                {"a": "correct", "b": "incorrect"},
            ),
        ]
        for priorities, grades in scenarios:
            with self.subTest(grades=grades):
                calls = []

                def commit(mapping, calls=calls):
                    calls.append(mapping)

                batch = Batch(priorities, commit, timeout=5)
                fields = _drive(batch, grades)
                self.assertTrue(all(kind == "ok" for kind, _ in fields.values()))
                identity = {name: name for name in priorities}
                self.assertEqual({name: value for name, (_, value) in fields.items()}, identity)
                self.assertEqual(calls, [])
                self.assertFalse(batch.commit_called)

    def test_timeout_returns_original_and_a_late_arrival_does_not_block(self):
        calls = []
        batch = Batch({"a": "important", "b": "normal"}, lambda mapping: calls.append(mapping), timeout=0.05)
        started = time.monotonic()
        self.assertEqual(batch.arrive("a", "correct"), "a")
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.0)
        self.assertEqual(calls, [])
        self.assertEqual(batch.reason, "timeout")

        started = time.monotonic()
        self.assertEqual(batch.arrive("b", "correct"), "b")
        self.assertLess(time.monotonic() - started, 0.2)
        self.assertEqual(calls, [])

    def test_zero_timeout_is_immediately_original(self):
        calls = []
        batch = Batch({"a": "important", "b": "normal"}, lambda mapping: calls.append(mapping), timeout=0)
        self.assertEqual(batch.arrive("a", "correct"), "a")
        self.assertEqual(calls, [])
        self.assertEqual(batch.reason, "timeout")

    def test_drop_unblocks_waiters_and_never_commits(self):
        calls = []
        batch = Batch({"a": "important", "b": "normal"}, lambda mapping: calls.append(mapping), timeout=5)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(batch.arrive, "a", "correct")
            # Whether this lands before or after a arrives, the batch becomes incomplete.
            batch.drop("b")
            self.assertEqual(future.result(timeout=1), "a")
        self.assertEqual(batch.reason, "incomplete")
        self.assertEqual(calls, [])

        # A member dropped from the start and a member arriving late both stay original.
        batch2 = Batch({"a": "important", "b": "normal"}, lambda mapping: calls.append(mapping), timeout=5)
        batch2.drop("a")
        self.assertEqual(batch2.arrive("b", "correct"), "b")
        self.assertEqual(batch2.arrive("a", "correct"), "a")
        self.assertEqual(calls, [])

    def test_one_drop_resolves_at_once_without_waiting_for_other_members(self):
        calls = []
        batch = Batch(
            {"a": "important", "b": "normal", "c": "simple"},
            lambda mapping: calls.append(mapping),
            timeout=5,
        )
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(batch.arrive, "a", "correct")
            batch.drop("b")
            self.assertEqual(future.result(timeout=1), "a")
        self.assertEqual(batch.reason, "incomplete")
        self.assertFalse(batch.commit_called)
        self.assertEqual(batch.arrive("c", "correct"), "c")
        self.assertEqual(calls, [])

    def test_validation_errors_are_local(self):
        with self.assertRaises(ValueError):
            Batch({"a": "important"}, lambda mapping: None, timeout=-1)
        with self.assertRaises(TypeError):
            Batch({"a": "important"}, None)
        batch = Batch({"a": "important", "b": "normal"}, lambda mapping: None, timeout=5)
        with self.assertRaises(KeyError):
            batch.arrive("unknown", "correct")
        with self.assertRaises(ValueError):
            batch.arrive("a", "excellent")

    def test_timeout_and_arrival_boundary_are_all_or_nothing(self):
        priorities = {"a": "important", "b": "normal", "c": "simple"}
        grades = {"a": "incorrect", "b": "incorrect", "c": "correct"}
        expected = assign(priorities, grades)
        names = list(grades)

        for delay in (0.0, 0.005, 0.01, 0.015, 0.02, 0.025, 0.03):
            with self.subTest(delay=delay):
                calls = []

                def commit(mapping, calls=calls):
                    calls.append(dict(mapping))

                batch = Batch(priorities, commit, timeout=0.02)
                barrier = threading.Barrier(len(names))

                def one(name):
                    barrier.wait()
                    time.sleep(delay)
                    try:
                        return ("ok", batch.arrive(name, grades[name]))
                    except BaseException as exc:  # noqa: BLE001
                        return ("error", exc)

                with ThreadPoolExecutor(max_workers=len(names)) as pool:
                    fields = list(pool.map(one, names))
                self.assertTrue(all(kind == "ok" for kind, _ in fields))
                actual = dict(zip(names, (value for _, value in fields)))
                if calls:
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(actual, expected)
                    self.assertEqual(len(set(actual.values())), len(names))
                else:
                    self.assertEqual(actual, {name: name for name in priorities})
                self.assertLessEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
