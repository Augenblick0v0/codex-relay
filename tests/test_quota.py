"""Offline tests for relay.quota (T04).

Covers the acceptance list in the T04 plan and the §02/§03 rules:
trial tiers, gate boundaries, late-evidence hints, daily quota arithmetic,
usage aggregation, dated price versions, manual account statements,
reconciliation, pause scope and the never-raise rule.
"""

from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from relay import quota  # noqa: E402

M = quota.USD_MICROS
SH = timezone(timedelta(hours=8))


def record(day_index, passed, **extra):
    """One judgement record with a monotonically increasing recorded_at."""
    stamp = (datetime(2026, 12, 1, tzinfo=SH) + timedelta(minutes=day_index)).isoformat()
    row = {"recorded_at": stamp, "passed": passed}
    row.update(extra)
    return row


def window_records(passed_count, total=20):
    return [record(i, i < passed_count) for i in range(total)]


class TrialTierTests(unittest.TestCase):
    def test_five_tiers(self):
        self.assertEqual(quota.trial_limit_micros(0), 25 * M)
        self.assertEqual(quota.trial_limit_micros(1), 45 * M)
        self.assertEqual(quota.trial_limit_micros(2), 70 * M)
        self.assertEqual(quota.trial_limit_micros(3), 95 * M)
        self.assertEqual(quota.trial_limit_micros(4), 120 * M)
        self.assertEqual(quota.trial_limit_micros(9), 120 * M)

    def test_tier_gap_is_advisory(self):
        tier = quota.trial_tier(2)
        self.assertTrue(tier["advisory"])
        self.assertFalse(tier["grants_authorization"])
        self.assertEqual(tier["limit_usd"], "70.00")
        self.assertEqual(tier["gap_micros"], 25 * M)
        self.assertEqual(tier["qualified_needed"], 1)
        self.assertIsNone(quota.trial_tier(4)["gap_micros"])

    def test_negative_rejected(self):
        with self.assertRaises(ValueError):
            quota.trial_limit_micros(-1)


class TrialQuoteTests(unittest.TestCase):
    def test_spec_example(self):
        out = quota.trial_quote(
            qualified=2,
            judged=3,
            gross_micros=42 * M,
            released_micros=18 * M,
            held_micros=7 * M,
        )
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["net_occupancy_micros"], 31 * M)
        self.assertEqual(out["available_micros"], 39 * M)
        self.assertEqual(out["per_request_reference_micros"], 25 * M)
        self.assertTrue(out["advisory"])
        self.assertFalse(out["grants_authorization"])

    def test_held_becomes_actual(self):
        # 42+7−18 was 31; after H 7 becomes actual: G=47, R=18, H=0 -> 29.
        out = quota.trial_quote(
            qualified=2, judged=3, gross_micros=47 * M, released_micros=18 * M, held_micros=0
        )
        self.assertEqual(out["net_occupancy_micros"], 29 * M)
        self.assertEqual(out["available_micros"], 41 * M)

    def test_incomplete_is_not_a_number(self):
        out = quota.trial_quote(qualified=None, gross_micros=None)
        self.assertEqual(out["status"], "reconciliation_incomplete")
        self.assertIn("missing_qualified", out["reasons"])
        self.assertIsNone(out["available_micros"])

    def test_release_above_gross(self):
        out = quota.trial_quote(
            qualified=1, gross_micros=10 * M, released_micros=12 * M, held_micros=0
        )
        self.assertIn("released_exceeds_gross", out["reasons"])
        self.assertIsNone(out["available_micros"])

    def test_currency_cycle_and_dedupe_conditions(self):
        for kwargs, reason in (
            ({"currency_matches": False}, "currency_mismatch"),
            ({"cycle_matches": False}, "cycle_mismatch"),
            ({"reservation_dedupe_ok": False}, "reservation_dedupe_failed"),
            ({"held_overlaps_gross": True}, "held_overlaps_gross"),
        ):
            out = quota.trial_quote(
                qualified=0,
                gross_micros=0,
                released_micros=0,
                held_micros=0,
                **kwargs,
            )
            self.assertIn(reason, out["reasons"])

    def test_qualified_above_judged(self):
        out = quota.trial_quote(
            qualified=3, judged=2, gross_micros=0, released_micros=0, held_micros=0
        )
        self.assertIn("qualified_exceeds_judged", out["reasons"])


class VersionTests(unittest.TestCase):
    def test_late_older_version_never_overrides_newer(self):
        events = [
            {"source_id": "s1", "version": 2, "passed": False},
            {"source_id": "s1", "version": 1, "passed": True},
            {"source_id": "s2", "version": 1, "passed": True},
            {"source_id": "s2", "version": 1, "passed": True},
        ]
        latest = quota.latest_effective(events)
        self.assertEqual(len(latest), 2)
        self.assertEqual(latest[0]["version"], 2)
        self.assertFalse(latest[0]["passed"])
        summary = quota.judgment_summary(events)
        self.assertEqual(summary["judged"], 2)
        self.assertEqual(summary["passed"], 1)
        self.assertEqual(summary["duplicates_ignored"], 2)

    def test_rejudged_pass_withdraws_release(self):
        events = [
            {"source_id": "s1", "version": 1, "passed": True, "released_micros": 5 * M},
            {"source_id": "s1", "version": 2, "passed": False, "released_micros": 0},
        ]
        self.assertEqual(quota.judgment_summary(events)["released_micros"], 0)


class GateTests(unittest.TestCase):
    def test_first_eval_4_of_5_fails_5_of_5_passes(self):
        self.assertEqual(quota.first_eval_gate(4, 5)["status"], "fail")
        self.assertIsNone(quota.first_eval_gate(4, 5)["projected_limit"])
        passed = quota.first_eval_gate(5, 5)
        self.assertEqual(passed["status"], "pass")
        self.assertEqual(passed["projected_limit"], 4)
        self.assertEqual(quota.first_eval_gate(4, 4)["status"], "not_due")

    def test_t1_8_of_10_fails_9_of_10_passes(self):
        self.assertEqual(quota.t1_gate(8, 10)["status"], "fail")
        self.assertEqual(quota.t1_gate(9, 10)["status"], "pass")
        self.assertEqual(quota.t1_gate(9, 9)["status"], "not_due")
        self.assertEqual(quota.t1_gate(17, 20)["status"], "pass")

    def test_unlimited_28_of_30_and_29_of_30(self):
        out = quota.unlimited_gate(
            judged=30,
            passed=28,
            current_limit=32,
            recent_passed=19,
            efficiency="0.45",
            hard_violations=0,
            low_cache_loss=False,
        )
        self.assertEqual(out["status"], "fail")
        self.assertFalse(out["qualified"])
        out = quota.unlimited_gate(
            judged=30,
            passed=29,
            current_limit=32,
            recent_passed=19,
            efficiency="0.45",
            hard_violations=0,
            low_cache_loss=False,
        )
        self.assertEqual(out["status"], "pass")
        self.assertTrue(out["qualified"])

    def test_unlimited_recent_20_18_vs_19(self):
        base = dict(
            judged=30,
            passed=30,
            current_limit=32,
            efficiency="0.45",
            hard_violations=0,
            low_cache_loss=False,
        )
        self.assertEqual(quota.unlimited_gate(recent_passed=18, **base)["status"], "fail")
        self.assertEqual(quota.unlimited_gate(recent_passed=19, **base)["status"], "pass")

    def test_efficiency_boundary_0_449_vs_0_45(self):
        self.assertEqual(quota.efficiency_gate("0.449")["status"], "fail")
        self.assertEqual(quota.efficiency_gate("0.45")["status"], "pass")
        self.assertEqual(quota.efficiency_gate(None)["status"], "unknown")

    def test_efficiency_value_zero_cost_is_unknown(self):
        self.assertIsNone(quota.efficiency_value(216000, 0))
        value = quota.efficiency_value(216000, 480000)
        self.assertEqual(str(value), "0.45")

    def test_missing_hard_violations_and_low_cache_are_unknown(self):
        out = quota.unlimited_gate(
            judged=30,
            passed=30,
            current_limit=32,
            recent_passed=19,
            efficiency="0.45",
        )
        self.assertEqual(out["status"], "unknown")
        keys = {item["key"] for item in out["missing"]}
        self.assertIn("hard_violations", keys)
        self.assertIn("low_cache_loss", keys)
        for item in out["missing"]:
            self.assertTrue(item["explanation"])

    def test_cache_hit_rate_cannot_substitute(self):
        out = quota.unlimited_gate(
            judged=30,
            passed=30,
            current_limit=32,
            recent_passed=19,
            efficiency="0.45",
            hard_violations=0,
            cache_hit_rate="99%",
        )
        low = next(c for c in out["conditions"] if c["key"] == "low_cache_loss")
        self.assertEqual(low["status"], "unknown")

    def test_hard_violation_fails(self):
        out = quota.unlimited_gate(
            judged=30,
            passed=30,
            current_limit=32,
            recent_passed=19,
            efficiency="0.45",
            hard_violations=1,
            low_cache_loss=False,
        )
        self.assertEqual(out["status"], "fail")

    def test_recent_window_records_used_for_recent_20(self):
        out = quota.unlimited_gate(
            judged=30,
            passed=30,
            current_limit=32,
            recent_window_records=window_records(19),
            efficiency="0.45",
            hard_violations=0,
            low_cache_loss=False,
        )
        condition = next(c for c in out["conditions"] if c["key"] == "recent_20_19")
        self.assertEqual(condition["status"], "pass")


class LateWindowCapTests(unittest.TestCase):
    def test_boundaries_7_8_12_13(self):
        self.assertEqual(quota.late_window_cap(window_records(7))["cap"], 2)
        self.assertEqual(quota.late_window_cap(window_records(8))["cap"], 4)
        self.assertEqual(quota.late_window_cap(window_records(12))["cap"], 4)
        self.assertIsNone(quota.late_window_cap(window_records(13))["cap"])
        self.assertEqual(quota.late_window_cap(window_records(13))["status"], "none")

    def test_not_full_window(self):
        out = quota.late_window_cap(window_records(3, total=19))
        self.assertEqual(out["status"], "not_full")
        self.assertIsNone(out["cap"])

    def test_hint_only_and_strictest(self):
        out = quota.late_window_cap(window_records(7))
        self.assertTrue(out["advisory"])
        self.assertFalse(out["confirmed"])
        self.assertEqual(quota.strictest_cap(None, 4, 2), 2)
        self.assertIsNone(quota.strictest_cap(None, None))


class DailyQuoteTests(unittest.TestCase):
    def test_daily_arithmetic_and_cross_day(self):
        out = quota.daily_quote(
            day="2026-12-26",
            daily_limit_micros=100 * M,
            settled_micros=30 * M,
            reservations=[
                {"amount_micros": 20 * M, "attribution_date": "2026-12-26"},
                {"amount_micros": 50 * M, "attribution_date": "2026-12-25"},
                {"amount_micros": 10 * M},
            ],
        )
        self.assertEqual(out["same_day_open_micros"], 20 * M)
        self.assertEqual(out["excluded_cross_day_micros"], 50 * M)
        self.assertEqual(out["available_micros"], 50 * M)
        self.assertEqual(out["status"], "incomplete")

    def test_beijing_midnight_attribution(self):
        # 2026-12-25T16:00Z is 2026-12-26 00:00 in Beijing.
        out = quota.daily_quote(
            day="2026-12-26",
            daily_limit_micros=100 * M,
            settled_micros=0,
            reservations=[{"amount_micros": 1, "attribution_date": "2026-12-25T16:00:00Z"}],
        )
        self.assertEqual(out["same_day_open_micros"], 1)

    def test_unlimited_and_unknown(self):
        out = quota.daily_quote(day="2026-12-26", unlimited=True)
        self.assertEqual(out["status"], "unlimited")
        self.assertIsNone(out["available_micros"])
        self.assertIn("不限日额", out["quota_label"])
        missing = quota.daily_quote(day="2026-12-26", daily_limit_micros=None)
        self.assertEqual(missing["status"], "unknown")
        self.assertIn("daily_limit", missing["missing"])

    def test_available_never_negative(self):
        out = quota.daily_quote(
            day="2026-12-26", daily_limit_micros=10 * M, settled_micros=20 * M
        )
        self.assertEqual(out["available_micros"], 0)


class UsageSummaryTests(unittest.TestCase):
    def test_aggregate_example(self):
        out = quota.usage_summary(
            [
                {
                    "request_id": "r1",
                    "input_tokens": 1000,
                    "output_tokens": 200,
                    "cached_input_tokens": 600,
                    "reasoning_tokens": 80,
                    "usage_verified": True,
                },
                {
                    "request_id": "r2",
                    "input_tokens": 1500,
                    "output_tokens": 300,
                    "cached_input_tokens": 900,
                    "reasoning_tokens": 120,
                    "usage_verified": True,
                },
                {"request_id": "r3", "usage_verified": False},
            ]
        )
        self.assertEqual(out["input_tokens"], 2500)
        self.assertEqual(out["output_tokens"], 500)
        self.assertEqual(out["total_tokens"], 3000)
        self.assertEqual(out["cached_input_tokens"], 1500)
        self.assertEqual(out["cache_hit_rate_percent"], "60.00")
        self.assertEqual(out["coverage"], "2/3")
        self.assertEqual(out["no_usage"], 1)

    def test_empty_cache_is_known_zero(self):
        out = quota.usage_summary(
            [{"input_tokens": 100, "output_tokens": 10, "cached_input_tokens": 0}]
        )
        self.assertEqual(out["cache_hit_rate_percent"], "0.00")
        self.assertEqual(out["cache_status"], "ok")

    def test_missing_cache_breakdown_is_unknown(self):
        out = quota.usage_summary([{"input_tokens": 100, "output_tokens": 10}])
        self.assertEqual(out["cache_status"], "unknown")
        self.assertIsNone(out["cache_hit_rate_percent"])
        self.assertIsNone(out["cached_input_tokens"])

    def test_cache_above_input_unknown(self):
        out = quota.usage_summary(
            [{"input_tokens": 100, "output_tokens": 10, "cached_input_tokens": 101}]
        )
        self.assertEqual(out["cache_status"], "unknown")

    def test_duplicate_sampling_deduped_by_request_version(self):
        rows = [
            {"request_id": "r1", "version": 1, "input_tokens": 1000, "output_tokens": 100},
            {"request_id": "r1", "version": 2, "input_tokens": 100, "output_tokens": 10},
            {"request_id": "r1", "version": 2, "input_tokens": 100, "output_tokens": 10},
        ]
        out = quota.usage_summary(rows)
        self.assertEqual(out["requests"], 1)
        self.assertEqual(out["input_tokens"], 100)
        self.assertEqual(out["output_tokens"], 10)


class PriceVersionTests(unittest.TestCase):
    def make_versions(self):
        v1 = quota.make_price_version(
            price_version="v1",
            provider="p",
            model="m",
            effective_from="2026-01-01T00:00:00+08:00",
            input_per_mtok="10",
            cached_input_per_mtok="1",
            output_per_mtok="20",
            reasoning_per_mtok="5",
        )
        v2 = quota.make_price_version(
            price_version="v2",
            provider="p",
            model="m",
            effective_from="2026-06-01T00:00:00+08:00",
            input_per_mtok="12",
            cached_input_per_mtok="1",
            output_per_mtok="24",
            reasoning_per_mtok="6",
        )
        return [v1, v2]

    def test_dated_selection_keeps_old_versions(self):
        versions = self.make_versions()
        self.assertEqual(len(versions), 2)
        chosen = quota.select_price_version(
            versions, provider="p", model="m", at="2026-05-01T00:00:00+08:00"
        )
        self.assertEqual(chosen["price_version"], "v1")
        chosen = quota.select_price_version(
            versions, provider="p", model="m", at="2026-07-01T00:00:00+08:00"
        )
        self.assertEqual(chosen["price_version"], "v2")
        self.assertIsNone(
            quota.select_price_version(
                versions, provider="x", model="m", at="2026-07-01T00:00:00+08:00"
            )
        )

    def test_full_estimate(self):
        price = self.make_versions()[0]
        usage = {
            "input_tokens": 1000,
            "output_tokens": 200,
            "cached_input_tokens": 600,
            "reasoning_tokens": 80,
            "usage_verified": True,
        }
        out = quota.estimate_cost(usage, price)
        self.assertEqual(out["status"], "full_estimate")
        self.assertEqual(out["amount_micros"], 7400)
        self.assertEqual(out["components_micros"]["uncached_input"], 4000)
        self.assertEqual(out["components_micros"]["cached_input"], 600)
        self.assertEqual(out["components_micros"]["output"], 2400)
        self.assertEqual(out["components_micros"]["reasoning"], 400)

    def test_missing_price_is_unknown_not_fabricated(self):
        usage = {
            "input_tokens": 1000,
            "output_tokens": 200,
            "cached_input_tokens": 600,
            "usage_verified": True,
        }
        out = quota.estimate_cost(usage, None)
        self.assertEqual(out["status"], "unknown")
        self.assertIsNone(out["amount_micros"])
        self.assertEqual(out["reason"], "missing_price")

    def test_missing_cache_breakdown_unknown(self):
        price = self.make_versions()[0]
        out = quota.estimate_cost({"input_tokens": 1000, "output_tokens": 200}, price)
        self.assertEqual(out["status"], "unknown")
        self.assertEqual(out["reason"], "missing_cache_breakdown")

    def test_platform_actual_kept(self):
        out = quota.estimate_cost(
            {"input_tokens": 1, "output_tokens": 1}, None, actual_micros=1234
        )
        self.assertEqual(out["status"], "platform_actual")
        self.assertEqual(out["amount_micros"], 1234)


class StatementImportTests(unittest.TestCase):
    def test_import_is_statistics_only(self):
        payload = {
            "observed_at": "2026-12-26T12:00:00+08:00",
            "currency": "USD",
            "account_id": "acct-1",
            "amounts": {"gross_micros": 42 * M},
            "counts": {"judged": 3, "passed": 2, "qualified": 2},
        }
        out = quota.import_account_statement(payload)
        self.assertTrue(out["ok"])
        self.assertTrue(out["statistics_only"])
        self.assertFalse(out["grants_authorization"])
        self.assertFalse(out["authorization_changed"])
        self.assertEqual(out["limit_change"], 0)
        self.assertIsNone(out["authorized_limit"])
        self.assertEqual(out["derived_trial_tier"]["limit_micros"], 70 * M)

    def test_authorized_limit_is_echoed_not_changed(self):
        payload = {"observed_at": "2026-12-26T12:00:00+08:00"}
        out = quota.import_account_statement(payload, authorized_limit=4)
        self.assertEqual(out["authorized_limit"], 4)
        self.assertEqual(out["limit_change"], 0)
        self.assertFalse(out["authorization_changed"])

    def test_credential_fields_rejected(self):
        out = quota.import_account_statement(
            {"observed_at": "2026-12-26T12:00:00+08:00", "api_key": "nope"}
        )
        self.assertFalse(out["ok"])
        self.assertIn("credential_field_rejected", out["errors"])

    def test_invalid_observed_at(self):
        out = quota.import_account_statement({"observed_at": "not-a-date"})
        self.assertFalse(out["ok"])
        self.assertIn("invalid_observed_at", out["errors"])


class ReconcileTests(unittest.TestCase):
    def test_match_replaces_never_adds(self):
        statement = {
            "currency": "USD",
            "lines": [
                {"line_id": "l1", "request_id": "r1", "amount_micros": 1000},
                {"line_id": "l2", "amount_micros": 500},
            ],
        }
        local = [{"request_id": "r1", "amount_micros": 800}]
        out = quota.reconcile_account(statement, local)
        self.assertEqual(out["status"], "reconciled")
        self.assertEqual(out["counts"]["matched"], 1)
        self.assertEqual(out["counts"]["other_or_unmatched"], 1)
        self.assertEqual(out["matched"][0]["platform_amount_micros"], 1000)
        self.assertTrue(out["matched"][0]["replaced_not_added"])
        self.assertEqual(out["double_count_avoided_micros"], 800)
        self.assertEqual(out["platform_total_micros"], 1500)
        self.assertEqual(out["adjusted_total_micros"], 1500)

    def test_amount_candidates_are_not_auto_merged(self):
        statement = {"currency": "USD", "lines": [{"line_id": "l2", "amount_micros": 500}]}
        local = [{"request_id": "r2", "amount_micros": 500}]
        out = quota.reconcile_account(statement, local)
        self.assertEqual(out["counts"]["matched"], 0)
        self.assertEqual(out["counts"]["other_or_unmatched"], 1)
        self.assertEqual(out["counts"]["local_unmatched"], 1)
        self.assertEqual(out["candidates"][0]["merged"], False)

    def test_duplicate_line_uses_highest_version(self):
        statement = {
            "currency": "USD",
            "lines": [
                {"line_id": "l1", "amount_micros": 100, "version": 1},
                {"line_id": "l1", "amount_micros": 250, "version": 2},
            ],
        }
        out = quota.reconcile_account(statement, [])
        self.assertEqual(out["counts"]["duplicates_ignored"], 1)
        self.assertEqual(out["platform_total_micros"], 250)

    def test_snapshot_delta_needs_confirmation(self):
        statement = {"currency": "USD", "lines": []}
        ignored = quota.reconcile_account(
            statement, [], snapshot_delta_micros=90, delta_confirmed_uncovered=False
        )
        self.assertEqual(ignored["adjusted_total_micros"], 0)
        self.assertEqual(ignored["snapshot_delta_ignored_micros"], 90)
        applied = quota.reconcile_account(
            statement, [], snapshot_delta_micros=90, delta_confirmed_uncovered=True
        )
        self.assertEqual(applied["adjusted_total_micros"], 90)

    def test_currency_mismatch_incomplete(self):
        out = quota.reconcile_account(
            {"currency": "USD", "lines": [{"line_id": "l1", "amount_micros": 1, "currency": "EUR"}]},
            [],
        )
        self.assertEqual(out["status"], "reconciliation_incomplete")
        self.assertIn("currency_mismatch", out["reasons"])


class PauseAndBoundTests(unittest.TestCase):
    def test_pause_thresholds(self):
        self.assertTrue(quota.pause_status(judged=10, passed=2)["triggered"])  # 20%
        self.assertTrue(quota.pause_status(judged=25, passed=12)["triggered"])  # 48%
        self.assertFalse(quota.pause_status(judged=30, passed=29)["triggered"])

    def test_unknown_authorization_and_stale_snapshot_pause(self):
        out = quota.pause_status(
            judged=30, passed=30, authorization_known=False, platform_paused=False,
            snapshot_age_seconds=1,
        )
        self.assertTrue(out["triggered"])
        self.assertIn("authorization_unknown", out["reasons"])
        out = quota.pause_status(
            judged=30, passed=30, authorization_known=True, platform_paused=False,
            snapshot_age_seconds=9999,
        )
        self.assertIn("snapshot_stale", out["reasons"])
        self.assertEqual(out["scope"], "auto_outbound")

    def test_clear_requires_known_fresh_not_paused(self):
        out = quota.pause_status(
            judged=30, passed=30, authorization_known=True, platform_paused=False,
            snapshot_age_seconds=10,
        )
        self.assertEqual(out["status"], "clear")
        self.assertTrue(out["allow_auto_outbound"])
        self.assertFalse(out["does_not_change_authorization"] is False)

    def test_bounded_limit_never_raises_actual(self):
        self.assertEqual(quota.bounded_limit(4, 8), 4)
        self.assertEqual(quota.bounded_limit(4, 2), 2)
        self.assertEqual(quota.bounded_limit(4, None), 4)
        self.assertLessEqual(quota.bounded_limit(4, 100), 4)


class RuleRegistryAndSampleTests(unittest.TestCase):
    def test_rule_registry_marks_hints_unconfirmed(self):
        self.assertTrue(quota.rule_info("unlimited_gate@2026-12-26")["confirmed"])
        self.assertFalse(quota.rule_info("window_cap@late")["confirmed"])
        self.assertEqual(quota.rule_info("window_cap@late")["status"], "hint")
        self.assertEqual(quota.rule_info("window_cap@early")["status"], "legacy")

    def test_sample_web_view_is_json_serialisable(self):
        view = quota.sample_web_view()
        json.dumps(view)
        self.assertTrue(view["advisory"])
        self.assertFalse(view["grants_authorization"])
        self.assertTrue(view["trial"]["advisory"])
        self.assertEqual(view["trial"]["net_occupancy_micros"], 31 * M)

    def test_beijing_date_and_usd_text(self):
        self.assertEqual(quota.beijing_date("2025-12-31T16:00:00Z"), "2026-01-01")
        self.assertEqual(quota.usd_text(70 * M), "70.00")

    def test_missing_explanations_shape(self):
        out = quota.unlimited_gate(judged=None, passed=None)
        for item in quota.missing_explanations(out["conditions"]):
            self.assertIn("explanation", item)
            self.assertTrue(item["explanation"])


if __name__ == "__main__":
    unittest.main()
