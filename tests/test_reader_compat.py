"""Offline compatibility tests for optional reader metadata (T02)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import unittest

from relay import account

SH = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 26, 4, 0, 0, tzinfo=SH)


def base(**overrides):
    snapshot = {
        "observed_at": "2026-12-26T04:00:00+08:00",
        "pass_rate": "96.0%",
        "passed": 20,
        "judged": 21,
        "failed": 1,
        "in_progress": 0,
        "limit": 32,
        "max_limit": 32,
        "next_review": None,
        "threshold_percent": None,
    }
    snapshot.update(overrides)
    return snapshot


OPTIONAL = {
    "reader_version": "pirten-visible-v2",
    "language": "zh",
    "layout": "zh-first-review-v1",
    "field_count": 14,
    "structure_fingerprint": "5f67a119cf80ed38",
    "effective_tier": "new",
    "authorization_status": "active",
    "amount_cents": 72500,
    "current_period_balance_cents": None,
}


class ReaderMetadataTests(unittest.TestCase):
    def test_optional_fields_are_whitelisted_and_survive(self):
        snap = account.normalize_snapshot(base(**OPTIONAL))
        self.assertIsNotNone(snap)
        assert snap is not None
        for key, value in OPTIONAL.items():
            self.assertEqual(snap[key], value)
        self.assertEqual(set(snap), set(account.SNAPSHOT_FIELDS) | set(account.OPTIONAL_SNAPSHOT_FIELDS))

    def test_old_snapshot_keeps_exact_whitelist(self):
        snap = account.normalize_snapshot(base())
        self.assertEqual(set(snap), set(account.SNAPSHOT_FIELDS))

    def test_unknown_or_malformed_optional_values_invalidate_the_whole_snapshot(self):
        for field, value in [
            ("reader_version", "pirten-visible-v999"),
            ("language", "fr"),
            ("layout", "zh-latest-v99"),
            ("field_count", -1),
            ("structure_fingerprint", "NOT-HEX"),
            ("effective_tier", "super"),
            ("authorization_status", "maybe"),
            ("amount_cents", -1),
            ("current_period_balance_cents", -2),
        ]:
            with self.subTest(field=field):
                self.assertIsNone(account.normalize_snapshot(base(**{field: value})))

    def test_validate_snapshot_separates_result_from_field_errors(self):
        good = account.validate_snapshot(base(**OPTIONAL))
        self.assertTrue(good["ok"])
        self.assertEqual(good["errors"], [])
        self.assertEqual(good["snapshot"]["amount_cents"], 72500)

        bad = account.validate_snapshot(base(limit="PRIVATE-VALUE", amount_cents=-1))
        self.assertFalse(bad["ok"])
        self.assertIsNone(bad["snapshot"])
        self.assertIn("limit", bad["errors"])
        self.assertIn("amount_cents", bad["errors"])
        self.assertNotIn("PRIVATE-VALUE", repr(bad))

        no_shape = account.validate_snapshot([])
        self.assertEqual(no_shape, {"ok": False, "snapshot": None, "errors": ["shape"]})

    def test_unknown_authorization_never_grants_slots_or_limit(self):
        for value in ("unknown", "suspended", "expired"):
            snap = base(authorization_status=value)
            self.assertIsNone(account.effective_limit({"follow_platform": True, "local_limit": 8}, snap, NOW))
            self.assertEqual(account.slots(snap, 8, 0, 0, NOW), 0)
        active = base(authorization_status="active")
        self.assertEqual(account.effective_limit({"follow_platform": True, "local_limit": 8}, active, NOW), 32)
        self.assertEqual(account.slots(active, 8, 0, 0, NOW), 8)
        # Snapshots from the old reader carry no authorization field.
        self.assertEqual(account.effective_limit({"follow_platform": True, "local_limit": 8}, base(), NOW), 32)

    def test_tier_is_observational_and_never_changes_limit(self):
        snap = account.normalize_snapshot(base(effective_tier="new"))
        assert snap is not None
        self.assertEqual(snap["effective_tier"], "new")
        self.assertEqual(account.effective_limit({"follow_platform": True, "local_limit": 8}, snap, NOW), 32)
        self.assertEqual(account.slots(snap, 8, 0, 0, NOW), 8)


if __name__ == "__main__":
    unittest.main()
