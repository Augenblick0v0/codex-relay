"""Offline tests for dashboard judgment_sync reads and pending-judgment todos."""
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from relay import dashboard, ledger
from relay.store import Store


def fake_judgment_module(states=None, pending=None, calls=None):
    """A protocol double; never a committed relay/judgment.py replacement."""
    module = types.ModuleType("relay.judgment")
    states = states or {}
    pending = pending or []
    calls = calls if calls is not None else []

    def public_states(root, session_ids):
        calls.append(("states", list(session_ids)))
        return {sid: states[sid] for sid in session_ids if sid in states}

    def pending_rows(root, limit=50):
        calls.append(("pending", limit))
        return list(pending)[:limit]

    module.public_states = public_states
    module.pending_rows = pending_rows
    return module


class DashboardJudgmentTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root = base / "state"
        self.conf = base / "conf"
        self.conf.mkdir()
        self.store = Store(self.root)

    def claim(self, run="run-j", task_name="A", ordinal=1):
        with self.store.tx() as db:
            return ledger.on_claim(db, run, task_name, ordinal)

    def test_old_install_has_null_contract_and_keeps_legacy_pending(self):
        sid = self.claim()
        self.store.ledger.record_judgment(
            "legacy-thinking", session_id=sid, result="thinking", passed=None,
            reason="等待平台判定",
        )

        with patch.object(dashboard, "_judgment_module", return_value=None):
            page = dashboard.sessions_page(self.root)
            self.assertIn("judgment_sync", page["sessions"][0])
            self.assertIsNone(page["sessions"][0]["judgment_sync"])

            detail = dashboard.session_detail(self.root, sid, conf=self.conf)
            self.assertTrue(detail["found"])
            self.assertIn("judgment_sync", detail)
            self.assertIsNone(detail["judgment_sync"])
            self.assertEqual(detail["judgment"]["result"], "thinking")
            self.assertFalse(detail["interventions"]["platform_judged"])

            missing = dashboard.session_detail(self.root, "ses-does-not-exist")
            self.assertFalse(missing["found"])
            self.assertIsNone(missing["judgment_sync"])

            todos = dashboard.todos(self.root, self.conf)
            self.assertEqual(todos["counts"]["pending_judgment"], 1)

    def test_public_state_is_whitelisted_and_bounded(self):
        sid = self.claim()
        sid_bad = self.claim(task_name="B", ordinal=2)
        states = {
            sid: {
                "state": "passed", "checked_at": 101, "recorded_at": 202,
                "user_turns": 3, "assistant_turns": 2,
                "match": "minute_turns", "reason": "轮数已达到",
                "phase": "confirmed", "settled_at": 303, "secret": "do not leak",
            },
            sid_bad: {"state": "not-a-state", "checked_at": 1},
        }
        with patch.dict(sys.modules, {"relay.judgment": fake_judgment_module(states)}):
            rows = {row["session_id"]: row for row in
                    dashboard.sessions_page(self.root)["sessions"]}

        self.assertEqual(rows[sid]["judgment_sync"], {
            "state": "passed", "checked_at": 101, "recorded_at": 202,
            "user_turns": 3, "assistant_turns": 2,
            "match": "minute_turns", "reason": "轮数已达到",
            "phase": "confirmed", "settled_at": 303,
        })
        self.assertNotIn("secret", rows[sid]["judgment_sync"])
        self.assertIsNone(rows[sid_bad]["judgment_sync"])

        view = dashboard._judgment_sync_view({
            "state": "failed", "checked_at": True, "recorded_at": -1,
            "user_turns": "3", "assistant_turns": 2.0,
            "match": "other", "reason": 7,
            "phase": "PRIVATE", "settled_at": 10 ** 20,
        })
        self.assertEqual(view, {
            "state": "failed", "checked_at": None, "recorded_at": None,
            "phase": "", "settled_at": None,
            "user_turns": None, "assistant_turns": None,
            "match": None, "reason": "",
        })
        self.assertEqual(dashboard._judgment_sync_view(
            {"state": "passed", "checked_at": 10 ** 20}), {
            "state": "passed", "checked_at": None, "recorded_at": None,
            "phase": "", "settled_at": None,
            "user_turns": None, "assistant_turns": None,
            "match": None, "reason": "",
        })

    def test_list_batches_once_and_detail_reads_one(self):
        ids = [self.claim(task_name=name, ordinal=i + 1)
               for i, name in enumerate("ABC")]
        states = {sid: {"state": "pending", "checked_at": i,
                        "recorded_at": None, "user_turns": i,
                        "assistant_turns": i, "match": None, "reason": ""}
                  for i, sid in enumerate(ids)}
        calls = []
        module = fake_judgment_module(states, calls=calls)
        with patch.dict(sys.modules, {"relay.judgment": module}):
            page = dashboard.sessions_page(self.root)
            state_calls = [item for item in calls if item[0] == "states"]
            self.assertEqual(len(state_calls), 1)
            self.assertCountEqual(state_calls[0][1], ids)
            self.assertEqual(page["total"], 3)
            for row in page["sessions"]:
                self.assertEqual(row["judgment_sync"]["state"], "pending")

            calls.clear()
            detail = dashboard.session_detail(self.root, ids[0], conf=self.conf)
            self.assertEqual(calls, [("states", [ids[0]])])
            self.assertEqual(detail["judgment_sync"]["state"], "pending")

    def test_platform_judged_keeps_only_passed_and_failed_verdicts(self):
        sid = self.claim()
        self.store.ledger.record_judgment(
            "excluded-source", session_id=sid, result="excluded",
            passed=None, state="excluded",
        )
        with self.store.tx() as db:
            db.execute("UPDATE ledger_sessions SET platform_status='excluded' WHERE session_id=?", (sid,))

        with patch.object(dashboard, "_judgment_module", return_value=None):
            detail = dashboard.session_detail(self.root, sid, conf=self.conf)
            self.assertFalse(detail["interventions"]["platform_judged"])

        for state, expected in (("excluded", False), ("pending", False),
                                ("passed", True), ("failed", True)):
            module = fake_judgment_module({sid: {"state": state, "checked_at": 1}})
            with patch.dict(sys.modules, {"relay.judgment": module}):
                detail = dashboard.session_detail(self.root, sid, conf=self.conf)
            self.assertEqual(detail["judgment_sync"]["state"], state)
            self.assertEqual(detail["interventions"]["platform_judged"], expected)

    def test_todos_merges_current_pending_and_latest_legacy_only_once(self):
        # Current controller source: duplicate sessions and an invalid state.
        pending = [
            {"session_id": "sid-pending", "state": "unmatched", "checked_at": 111},
            {"session_id": "sid-pending", "state": "pending", "checked_at": 222},
            {"session_id": "sid-bad", "state": "passed", "checked_at": 333},
            {"session_id": "sid-malformed", "state": [], "checked_at": 444},
        ]
        # Public state says this one has already concluded, so its old ledger
        # "thinking" row must not come back as a pending todo.
        states = {"sid-history": {"state": "passed", "checked_at": 10}}
        calls = []
        module = fake_judgment_module(states, pending, calls)

        self.store.ledger.record_judgment(
            "legacy-dup", session_id="sid-pending", result="thinking", passed=None)
        self.store.ledger.record_judgment(
            "legacy-stale", version=1, session_id="sid-stale",
            result="thinking", passed=None)
        self.store.ledger.record_judgment(
            "legacy-stale", version=2, session_id="sid-stale",
            result="failed", passed=False)
        self.store.ledger.record_judgment(
            "legacy-excluded", session_id="sid-excluded", result="excluded",
            passed=None, state="excluded")
        self.store.ledger.record_judgment(
            "legacy-live", version=1, session_id="sid-legacy",
            result="thinking", passed=None)
        self.store.ledger.record_judgment(
            "legacy-live", version=2, session_id="sid-legacy",
            result="thinking", passed=None)
        self.store.ledger.record_judgment(
            "legacy-history", session_id="sid-history", result="thinking", passed=None)

        with patch.dict(sys.modules, {"relay.judgment": module}):
            out = dashboard.todos(self.root, self.conf)
            overview_count = dashboard.overview(self.root, self.conf)["counts"]["pending_judgment"]

        cats = {item["key"]: item for item in out["categories"]}
        self.assertEqual(out["counts"]["pending_judgment"], 2)
        self.assertEqual(overview_count, 2)
        self.assertEqual(cats["pending_judgment"]["count"], 2)
        items = cats["pending_judgment"]["items"]
        self.assertEqual(items[0], {
            "session_id": "sid-pending", "state": "unmatched", "checked_at": 111,
        })
        self.assertEqual([item["session_id"] for item in items],
                         ["sid-pending", "sid-legacy"])
        self.assertIn(("pending", 50), [item for item in calls if item[0] == "pending"])

    def test_malformed_or_broken_optional_module_degrades_safely(self):
        sid = self.claim()
        self.store.ledger.record_judgment(
            "legacy-live", session_id=sid, result="thinking", passed=None)
        module = types.ModuleType("relay.judgment")

        def boom(*args, **kwargs):
            raise RuntimeError("bad optional module")

        module.public_states = boom
        module.pending_rows = boom
        with patch.dict(sys.modules, {"relay.judgment": module}):
            page = dashboard.sessions_page(self.root)
            self.assertIsNone(page["sessions"][0]["judgment_sync"])
            detail = dashboard.session_detail(self.root, sid, conf=self.conf)
            self.assertIsNone(detail["judgment_sync"])
            self.assertEqual(dashboard.todos(self.root, self.conf)["counts"]["pending_judgment"], 1)

    def test_missing_judgment_table_and_missing_methods_are_old_store_safe(self):
        sid = self.claim()
        with self.store.tx() as db:
            db.execute("DROP TABLE ledger_judgments")
        module = types.ModuleType("relay.judgment")
        # Neither method exists: reads must return null, never raise.
        with patch.dict(sys.modules, {"relay.judgment": module}):
            page = dashboard.sessions_page(self.root)
            self.assertIsNone(page["sessions"][0]["judgment_sync"])
            detail = dashboard.session_detail(self.root, sid, conf=self.conf)
            self.assertIsNone(detail["judgment_sync"])
            self.assertEqual(dashboard.todos(self.root, self.conf)["counts"]["pending_judgment"], 0)


if __name__ == "__main__":
    unittest.main()
