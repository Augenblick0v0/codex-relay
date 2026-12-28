"""Offline tests for relay.account (T03)."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from relay import account  # noqa: E402

SH = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 26, 4, 0, 0, tzinfo=SH)


def make_snapshot(**overrides):
    snapshot = {
        "observed_at": "2026-12-26T04:00:00+08:00",
        "pass_rate": None,
        "passed": 0,
        "judged": 0,
        "failed": 0,
        "in_progress": 0,
        "limit": 2,
        "max_limit": 32,
        "next_review": 5,
        "threshold_percent": 80.0,
    }
    snapshot.update(overrides)
    return snapshot


def completed(stdout="", returncode=0, stderr=""):
    return mock.Mock(returncode=returncode, stdout=stdout, stderr=stderr)


def record(day_offset, passed):
    stamp = datetime(2026, 12, 1, tzinfo=SH) + timedelta(days=day_offset)
    return {"recorded_at": stamp.isoformat(), "passed": passed}


class ReadStatusTests(unittest.TestCase):
    """subprocess.run is always mocked; the real status script is never run."""

    @mock.patch("relay.account.subprocess.run")
    def test_success_filters_to_whitelist(self, run):
        payload = make_snapshot(pass_rate="统计中", in_progress=1)
        payload["unexpected"] = "should not leak"
        run.return_value = completed(json.dumps(payload))

        result = account.read_status()

        self.assertEqual(set(result), {"ok"} | set(account.SNAPSHOT_FIELDS))
        self.assertIs(result["ok"], True)
        self.assertNotIn("unexpected", result)
        self.assertEqual(result["in_progress"], 1)
        self.assertEqual(result["pass_rate"], "统计中")
        run.assert_called_once()
        args, kwargs = run.call_args
        self.assertEqual(args[0], [account.STATUS_COMMAND])
        self.assertIs(kwargs["capture_output"], True)
        self.assertIs(kwargs["text"], True)
        self.assertEqual(kwargs["timeout"], account.STATUS_TIMEOUT)
        self.assertIs(kwargs["check"], False)
        self.assertNotIn("shell", kwargs)

    @mock.patch("relay.account.subprocess.run")
    def test_timeout_is_reported_safely(self, run):
        run.side_effect = subprocess.TimeoutExpired(cmd=account.STATUS_COMMAND, timeout=60)
        self.assertEqual(account.read_status(), {"ok": False, "error": "timeout"})

    @mock.patch("relay.account.subprocess.run")
    def test_missing_executable(self, run):
        run.side_effect = FileNotFoundError()
        self.assertEqual(account.read_status()["error"], "unavailable")

    @mock.patch("relay.account.subprocess.run")
    def test_needs_interactive_login_token(self, run):
        run.return_value = completed("NEEDS_INTERACTIVE_LOGIN\n", returncode=2)
        self.assertEqual(account.read_status()["error"], "needs_interactive_login")

    @mock.patch("relay.account.subprocess.run")
    def test_page_not_verified_token(self, run):
        run.return_value = completed("PAGE_NOT_VERIFIED 因为页面变了\n", returncode=3)
        self.assertEqual(account.read_status()["error"], "page_not_verified")

    @mock.patch("relay.account.subprocess.run")
    def test_nonzero_exit_does_not_echo_output(self, run):
        run.return_value = completed("secret page text", returncode=1)
        result = account.read_status()
        self.assertIs(result["ok"], False)
        self.assertEqual(result["error"], "exit_status")
        self.assertEqual(result["exit_code"], 1)
        self.assertNotIn("secret page text", json.dumps(result, ensure_ascii=False))

    @mock.patch("relay.account.subprocess.run")
    def test_empty_output(self, run):
        run.return_value = completed("", returncode=0)
        self.assertEqual(account.read_status()["error"], "empty_output")

    @mock.patch("relay.account.subprocess.run")
    def test_invalid_json(self, run):
        run.return_value = completed("{not json")
        self.assertEqual(account.read_status()["error"], "invalid_json")

    @mock.patch("relay.account.subprocess.run")
    def test_invalid_snapshot(self, run):
        run.return_value = completed(json.dumps({"observed_at": "2026-12-26T04:00:00+08:00"}))
        self.assertEqual(account.read_status()["error"], "invalid_snapshot")

    @mock.patch("relay.account.subprocess.run")
    def test_pass_rate_is_null_accepted(self, run):
        run.return_value = completed(json.dumps(make_snapshot(pass_rate=None)))
        self.assertIs(account.read_status()["ok"], True)


class SlotsTests(unittest.TestCase):
    def test_local_limit_binds_first(self):
        snap = make_snapshot(limit=8, in_progress=0)
        self.assertEqual(account.slots(snap, 1, 0, 0, NOW), 1)

    def test_platform_limit_binds(self):
        snap = make_snapshot(limit=2, in_progress=1)
        self.assertEqual(account.slots(snap, 10, 0, 0, NOW), 1)

    def test_running_already_in_in_progress_not_double_counted(self):
        snap = make_snapshot(limit=2, in_progress=1)
        self.assertEqual(account.slots(snap, 10, 1, 0, NOW), 1)

    def test_running_above_snapshot_is_defensive_not_double(self):
        snap = make_snapshot(limit=5, in_progress=1)
        # max(1, 3) leaves 2, not 5-1-3=1.
        self.assertEqual(account.slots(snap, 10, 3, 0, NOW), 2)

    def test_pending_subtracted_once(self):
        snap = make_snapshot(limit=4, in_progress=1)
        self.assertEqual(account.slots(snap, 10, 1, 2, NOW), 1)

    def test_pending_cannot_make_negative(self):
        snap = make_snapshot(limit=2, in_progress=0)
        self.assertEqual(account.slots(snap, 10, 0, 99, NOW), 0)

    def test_local_remaining_negative_returns_zero(self):
        snap = make_snapshot(limit=8, in_progress=0)
        self.assertEqual(account.slots(snap, 1, 2, 0, NOW), 0)

    def test_limit_is_authoritative_over_max_limit_and_pass_rate(self):
        snap = make_snapshot(limit=2, max_limit=32, pass_rate="100%", in_progress=0)
        self.assertEqual(account.slots(snap, 32, 0, 0, NOW), 2)

    def test_expired_snapshot_returns_zero(self):
        snap = make_snapshot(observed_at=(NOW - timedelta(seconds=121)).isoformat())
        self.assertEqual(account.slots(snap, 2, 0, 0, NOW, ttl=120), 0)

    def test_ttl_boundary_is_inclusive(self):
        snap = make_snapshot(observed_at=(NOW - timedelta(seconds=120)).isoformat())
        self.assertEqual(account.slots(snap, 2, 0, 0, NOW, ttl=120), 2)

    def test_snapshot_from_future_is_unknown(self):
        snap = make_snapshot(observed_at=(NOW + timedelta(seconds=1)).isoformat())
        self.assertEqual(account.slots(snap, 2, 0, 0, NOW), 0)

    def test_unknown_shapes_return_zero(self):
        self.assertEqual(account.slots(None, 2, 0, 0, NOW), 0)
        self.assertEqual(account.slots({}, 2, 0, 0, NOW), 0)
        self.assertEqual(account.slots({"ok": False, "error": "timeout"}, 2, 0, 0, NOW), 0)
        self.assertEqual(account.slots(make_snapshot(limit=-1), 2, 0, 0, NOW), 0)
        self.assertEqual(account.slots(make_snapshot(observed_at="bad"), 2, 0, 0, NOW), 0)

    def test_invalid_arguments_return_zero(self):
        snap = make_snapshot()
        self.assertEqual(account.slots(snap, 2, -1, 0, NOW), 0)
        self.assertEqual(account.slots(snap, 2, 0, 0, "not-a-time"), 0)
        self.assertEqual(account.slots(snap, 2, 0, 0, NOW, ttl=-1), 0)

    def test_naive_now_is_treated_as_shanghai(self):
        naive = NOW.replace(tzinfo=None)
        self.assertEqual(account.slots(make_snapshot(), 2, 0, 0, naive), 2)

    def test_returns_plain_int(self):
        result = account.slots(make_snapshot(), 2, 0, 0, NOW)
        self.assertIs(type(result), int)


class EvaluateTests(unittest.TestCase):
    def test_parse_pass_rate_shapes(self):
        self.assertEqual(account.parse_pass_rate("95%"), 95)
        self.assertEqual(account.parse_pass_rate(" 90.5 "), account.parse_pass_rate(90.5))
        self.assertIsNone(account.parse_pass_rate(None))
        self.assertIsNone(account.parse_pass_rate("统计中"))
        self.assertIsNone(account.parse_pass_rate("101"))
        self.assertIsNone(account.parse_pass_rate(-1))
        self.assertIsNone(account.parse_pass_rate(True))

    def test_unknown_rate_holds(self):
        result = account.evaluate(None, 2)
        self.assertEqual(result["band"], "unknown")
        self.assertEqual(result["action"], "hold")
        self.assertEqual(result["suggested_limit"], 2)
        self.assertIs(result["advisory"], True)

    def test_ge95_ramp_from_below_8(self):
        self.assertEqual(account.evaluate(100, 1)["suggested_limit"], 8)
        self.assertEqual(account.evaluate("95%", 1)["suggested_limit"], 8)

    def test_ge95_doubles_then_caps_at_32(self):
        self.assertEqual(account.evaluate(99, 8)["suggested_limit"], 16)
        self.assertEqual(account.evaluate(99, 16)["suggested_limit"], 32)
        self.assertEqual(account.evaluate(99, 32)["suggested_limit"], 32)

    def test_90_band_doubles_cap16(self):
        self.assertEqual(account.evaluate(90, 4)["suggested_limit"], 8)
        self.assertEqual(account.evaluate(94.999, 10)["suggested_limit"], 16)

    def test_85_band_cap8(self):
        self.assertEqual(account.evaluate(85, 1)["suggested_limit"], 2)
        self.assertEqual(account.evaluate(89.9, 8)["suggested_limit"], 8)

    def test_80_band_cap4(self):
        self.assertEqual(account.evaluate(80, 1)["suggested_limit"], 2)
        self.assertEqual(account.evaluate(84.9, 4)["suggested_limit"], 4)

    def test_60_band_caps_at_2_without_upgrade(self):
        self.assertEqual(account.evaluate(60, 8)["suggested_limit"], 2)
        self.assertEqual(account.evaluate(79.99, 2)["action"], "hold")

    def test_below60_drops_to_one(self):
        self.assertEqual(account.evaluate(59.99, 8)["suggested_limit"], 1)
        self.assertEqual(account.evaluate(0, 1)["suggested_limit"], 1)

    def test_max_limit_never_exceeded(self):
        self.assertEqual(account.evaluate(99, 16, max_limit=20)["suggested_limit"], 20)

    def test_invalid_limits_raise(self):
        with self.assertRaises(ValueError):
            account.evaluate(90, -1)
        with self.assertRaises(ValueError):
            account.evaluate(90, 1, -1)

    def test_evaluation_boundary(self):
        self.assertIsNone(account.evaluation_boundary(4))
        self.assertEqual(account.evaluation_boundary(5), 5)
        self.assertEqual(account.evaluation_boundary(9), 5)
        self.assertEqual(account.evaluation_boundary(14), 10)
        self.assertEqual(account.evaluation_boundary(15), 15)

    def test_evaluation_due_dedupes_same_boundary(self):
        self.assertEqual(account.evaluation_due(5, 0), 5)
        self.assertIsNone(account.evaluation_due(5, 5))
        self.assertEqual(account.evaluation_due(14, 5), 10)
        self.assertIsNone(account.evaluation_due(19, 15))
        self.assertEqual(account.evaluation_due(25, 15), 25)

    def test_dedupe_key_differs_per_boundary(self):
        self.assertNotEqual(
            account.evaluation_dedupe_key("a", 5), account.evaluation_dedupe_key("a", 10)
        )

    def test_forecast_only_when_due(self):
        not_due = account.evaluation_forecast(5, 5, pass_rate="99", current_limit=2)
        self.assertIs(not_due["due"], False)
        self.assertNotIn("suggested_limit", not_due)
        due = account.evaluation_forecast(10, 5, pass_rate="99", current_limit=8)
        self.assertIs(due["due"], True)
        self.assertIs(due["advisory"], True)
        self.assertEqual(due["suggested_limit"], 16)
        self.assertEqual(due["dedupe_key"], "eval:10")

    def test_prediction_is_never_read_by_slots(self):
        snap = make_snapshot(limit=1, in_progress=0, pass_rate="100%", max_limit=32)
        self.assertEqual(account.slots(snap, 32, 0, 0, NOW), 1)


class RecentWindowTests(unittest.TestCase):
    def test_latest_20_by_recorded_time_even_if_unsorted(self):
        records = [record(i, i % 2 == 0) for i in range(25)]
        records = records[12:] + records[:12]  # rotate: not in time order
        window = account.recent_window(records, 20)
        self.assertEqual(len(window), 20)
        stamps = [r["recorded_at"] for r in window]
        self.assertEqual(stamps, sorted(stamps, reverse=True))
        self.assertEqual(window[0]["recorded_at"], record(24, True)["recorded_at"])
        self.assertEqual(window[-1]["recorded_at"], record(5, True)["recorded_at"])
        self.assertNotIn(record(4, True), window)

    def test_incomplete_window_has_no_rate_or_cap(self):
        records = [record(i, True) for i in range(19)]
        self.assertIsNone(account.recent_window_pass_rate(records))
        self.assertIsNone(account.recent_window_cap(records))

    def test_window_cap_boundaries(self):
        self.assertEqual(account.recent_window_cap([record(i, i < 7) for i in range(20)]), 2)
        self.assertEqual(account.recent_window_cap([record(i, i < 8) for i in range(20)]), 4)
        self.assertEqual(account.recent_window_cap([record(i, i < 11) for i in range(20)]), 4)
        self.assertIsNone(account.recent_window_cap([record(i, i < 12) for i in range(20)]))

    def test_old_records_outside_window_do_not_count(self):
        records = [record(i, True) for i in range(20)] + [
            record(i, False) for i in range(20, 40)
        ]
        self.assertEqual(account.recent_window_pass_rate(records), 0)

    def test_missing_timestamp_raises(self):
        with self.assertRaises(ValueError):
            account.recent_window([{"passed": True}])

    def test_window_exemption_count_cap(self):
        self.assertEqual(account.window_exemption_count_cap(19), 0)
        self.assertEqual(account.window_exemption_count_cap(20), 4)
        self.assertEqual(account.window_exemption_count_cap(25), 5)


class LeakCapTests(unittest.TestCase):
    def test_below_ten_events_no_cap(self):
        self.assertIsNone(account.leak_cap(9))
        self.assertIsNone(account.leak_cap(9, 1000))

    def test_ten_events_without_denominator_is_conservative_cap4(self):
        self.assertEqual(account.leak_cap(10), 4)

    def test_share_must_exceed_five_percent(self):
        self.assertIsNone(account.leak_cap(10, 200))  # exactly 5%
        self.assertEqual(account.leak_cap(10, 199), 4)

    def test_invalid(self):
        with self.assertRaises(ValueError):
            account.leak_cap(-1)
        with self.assertRaises(ValueError):
            account.leak_cap(10, 0)


class ShortSessionTests(unittest.TestCase):
    def test_candidate_requires_under_15_turns_failed_and_allowed_reasons(self):
        self.assertTrue(account.is_short_session_candidate(14, True, ["轮数不足"]))
        self.assertFalse(account.is_short_session_candidate(15, True, ["轮数不足"]))
        self.assertFalse(account.is_short_session_candidate(3, False, ["轮数不足"]))
        self.assertFalse(account.is_short_session_candidate(3, True, ["轮数不足", "超时"]))
        self.assertFalse(account.is_short_session_candidate(3, True, []))
        self.assertTrue(
            account.is_short_session_candidate(
                0, True, ["insufficient_turns", "insufficient_tools", "missing_system_instruction"]
            )
        )

    def test_candidate_does_not_mean_exemption(self):
        result = account.is_short_session_candidate(1, True, ["轮数不足"])
        self.assertIs(result, True)
        self.assertIsInstance(result, bool)

    def test_global_count_cap_is_twenty_percent_floor(self):
        self.assertEqual(account.exemption_count_cap(4), 0)
        self.assertEqual(account.exemption_count_cap(5), 1)
        self.assertEqual(account.exemption_count_cap(19), 3)
        self.assertEqual(account.exemption_count_cap(20), 4)

    def test_global_spend_cap_is_twenty_percent(self):
        from decimal import Decimal

        self.assertEqual(account.exemption_spend_cap("100"), Decimal("20.0"))
        self.assertEqual(account.exemption_spend_cap(Decimal("10.50")), Decimal("2.100"))
        with self.assertRaises(ValueError):
            account.exemption_spend_cap(-1)


class SnapshotNormalizeTests(unittest.TestCase):
    def test_extra_fields_are_dropped(self):
        payload = make_snapshot()
        payload["cookies"] = "never"
        snap = account.normalize_snapshot(payload)
        self.assertNotIn("cookies", snap)
        self.assertEqual(set(snap), set(account.SNAPSHOT_FIELDS))

    def test_inconsistent_counts_are_rejected(self):
        self.assertIsNotNone(account.normalize_snapshot(make_snapshot(limit=3, max_limit=32)))
        # limit=2/max=32 is fine; now make limit > max:
        self.assertIsNone(account.normalize_snapshot(make_snapshot(limit=40, max_limit=32)))
        self.assertIsNone(account.normalize_snapshot(make_snapshot(passed=2, failed=1, judged=2)))

    def test_bad_types_rejected(self):
        self.assertIsNone(account.normalize_snapshot(make_snapshot(pass_rate=95)))
        self.assertIsNone(account.normalize_snapshot(make_snapshot(limit=True)))
        self.assertIsNone(account.normalize_snapshot(make_snapshot(threshold_percent="80")))
        self.assertIsNone(account.normalize_snapshot(make_snapshot(threshold_percent=101)))

    def test_threshold_boundaries_accepted(self):
        self.assertIsNotNone(account.normalize_snapshot(make_snapshot(threshold_percent=0)))
        self.assertIsNotNone(account.normalize_snapshot(make_snapshot(threshold_percent=100)))

    def test_both_review_fields_explicit_null_accepted_with_all_keys(self):
        payload = make_snapshot(next_review=None, threshold_percent=None)
        snap = account.normalize_snapshot(payload)
        self.assertEqual(snap, payload)
        self.assertEqual(set(snap), set(account.SNAPSHOT_FIELDS))
        self.assertIsNone(snap["next_review"])
        self.assertIsNone(snap["threshold_percent"])

    def test_review_null_requires_both_keys_present_and_both_null(self):
        self.assertIsNone(account.normalize_snapshot(make_snapshot(next_review=None)))
        self.assertIsNone(account.normalize_snapshot(make_snapshot(threshold_percent=None)))
        missing_next = make_snapshot(next_review=None, threshold_percent=None)
        del missing_next["next_review"]
        self.assertIsNone(account.normalize_snapshot(missing_next))
        missing_threshold = make_snapshot(next_review=None, threshold_percent=None)
        del missing_threshold["threshold_percent"]
        self.assertIsNone(account.normalize_snapshot(missing_threshold))

    def test_review_null_pair_still_rejects_invalid_values_and_counts(self):
        zero = account.normalize_snapshot(make_snapshot(next_review=0, threshold_percent=0))
        self.assertEqual(zero["next_review"], 0)
        self.assertEqual(zero["threshold_percent"], 0.0)
        for bad in (-1, 1.5, True, "5x"):
            self.assertIsNone(account.normalize_snapshot(make_snapshot(next_review=bad)), bad)
        for bad in ("80", 101, -1, True):
            self.assertIsNone(account.normalize_snapshot(make_snapshot(threshold_percent=bad)), bad)
        self.assertIsNone(
            account.normalize_snapshot(
                make_snapshot(next_review=None, threshold_percent=None, passed=2, failed=1, judged=2)
            )
        )
        self.assertIsNone(
            account.normalize_snapshot(
                make_snapshot(next_review=None, threshold_percent=None, limit=40, max_limit=32)
            )
        )


class T04AccountStatsAdapterTests(unittest.TestCase):
    """T04: manual statistics adapters only, never an authorization change."""

    def test_snapshot_to_statement_is_whitelisted(self):
        snap = make_snapshot(passed=2, judged=3, limit=4)
        snap["cookies"] = "never"
        payload = account.account_stats_from_snapshot(snap)
        self.assertEqual(payload["observed_at"], snap["observed_at"])
        self.assertEqual(payload["judged"], 3)
        self.assertNotIn("cookies", payload)
        self.assertNotIn("limit", payload)

    def test_import_stats_file_statistics_only(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "statement.json"
            path.write_text(
                json.dumps(
                    {
                        "observed_at": "2026-12-26T12:00:00+08:00",
                        "counts": {"judged": 3, "passed": 2, "qualified": 2},
                        "amounts": {"gross_micros": 42000000},
                    }
                ),
                encoding="utf-8",
            )
            out = account.import_account_stats_file(str(path), authorized_limit=4)
        self.assertTrue(out["ok"])
        self.assertTrue(out["statistics_only"])
        self.assertFalse(out["grants_authorization"])
        self.assertEqual(out["limit_change"], 0)
        self.assertEqual(out["authorized_limit"], 4)

    def test_import_stats_file_errors(self):
        out = account.import_account_stats_file("/nonexistent/statement.json")
        self.assertFalse(out["ok"])
        self.assertIn("unreadable_file", out["errors"])
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            path.write_text("{not json", encoding="utf-8")
            out = account.import_account_stats_file(str(path))
            self.assertIn("invalid_json", out["errors"])

    def test_account_quota_view_limit_comes_only_from_snapshot(self):
        snap = make_snapshot(passed=25, judged=30, limit=32)
        view = account.account_quota_view(
            snap, {"observed_at": "2026-12-26T00:00:00+08:00", "counts": {"judged": 30}}
        )
        self.assertEqual(view["authorized_limit"], 32)
        self.assertEqual(view["authorized_limit_source"], "snapshot")
        self.assertTrue(view["advisory"])
        self.assertFalse(view["grants_authorization"])
        self.assertIsNotNone(view["trial"])
        self.assertIsNotNone(view["first_eval"])

    def test_account_quota_view_never_fills_authorization_from_statement(self):
        view = account.account_quota_view(
            None, {"counts": {"judged": 5, "passed": 5}}
        )
        self.assertIsNone(view["authorized_limit"])
        self.assertEqual(view["trial"]["limit_micros"], 120 * 1_000_000)

    def test_upgrade_gap_next_boundary(self):
        snap = make_snapshot(passed=1, judged=1)
        gap = account.upgrade_gap(snap)
        self.assertEqual(gap["next_evaluation_boundary"], 5)
        self.assertEqual(gap["judged_until_next_evaluation"], 4)
        self.assertEqual(gap["trial_gap_micros"], 25 * 1_000_000)
        self.assertTrue(gap["advisory"])
        self.assertFalse(gap["grants_authorization"])

    def test_snapshot_age_negative_is_none(self):
        snap = make_snapshot(observed_at="2026-12-27T00:00:00+08:00")
        self.assertIsNone(
            account.snapshot_age_seconds(snap, datetime(2026, 12, 26, tzinfo=SH))
        )


if __name__ == "__main__":
    unittest.main()
