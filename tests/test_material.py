"""Offline tests for relay.material.

All material is synthetic text in temporary directories.  No test touches
the network, a real request, a credential, or the live repository.
"""

from __future__ import annotations

import copy
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from relay import material as m
from relay import workspace as ws
from relay.material import MaterialError


def _inv(entries: list[dict] | None = None) -> dict:
    if entries is None:
        entries = [
            {"id": "prompt", "kind": "text", "text": "hello material\n"},
            {"id": "shot", "kind": "image", "bytes": b"\x89PNG fake bytes"},
            {"id": "quote", "kind": "quote", "text": "quoted line\n"},
        ]
    return m.build_inventory(entries)


class InventoryTests(unittest.TestCase):
    def test_build_inventory_digests_entry_content(self) -> None:
        inventory = _inv([{"id": "prompt", "kind": "text", "text": "abc"}])
        entry = inventory["entries"][0]
        self.assertEqual(entry["sha256"], hashlib.sha256(b"abc").hexdigest())
        self.assertEqual(entry["size"], 3)
        self.assertEqual(inventory["count"], 1)
        self.assertEqual(inventory["total_bytes"], 3)

    def test_build_inventory_digest_is_order_independent(self) -> None:
        a = {"id": "a", "kind": "text", "text": "A"}
        b = {"id": "b", "kind": "text", "text": "B"}
        first = m.build_inventory([a, b])
        second = m.build_inventory([b, a])
        self.assertEqual(first["digest"], second["digest"])
        self.assertEqual([e["id"] for e in first["entries"]], ["a", "b"])

    def test_build_inventory_digest_changes_with_content(self) -> None:
        first = m.build_inventory([{"id": "a", "text": "one"}])
        second = m.build_inventory([{"id": "a", "text": "two"}])
        self.assertNotEqual(first["digest"], second["digest"])

    def test_build_inventory_rejects_duplicate_ids(self) -> None:
        with self.assertRaises(MaterialError):
            m.build_inventory([{"id": "a", "text": "1"}, {"id": "a", "text": "2"}])

    def test_build_inventory_bytes_are_not_retained(self) -> None:
        inventory = _inv([{"id": "shot", "kind": "image", "bytes": b"raw-bytes"}])
        self.assertNotIn("raw-bytes", json.dumps(inventory))
        self.assertNotIn("text", inventory["entries"][0])
        self.assertEqual(inventory["entries"][0]["size"], 9)

    def test_validate_inventory_accepts_built_inventory(self) -> None:
        inventory = _inv()
        self.assertEqual(m.validate_inventory(inventory), inventory)

    def test_validate_inventory_rejects_tampered_text(self) -> None:
        inventory = _inv()
        inventory["entries"][0]["text"] = "changed"
        with self.assertRaises(MaterialError):
            m.validate_inventory(inventory)

    def test_validate_inventory_rejects_tampered_count_and_digest(self) -> None:
        inventory = _inv()
        original = copy.deepcopy(inventory)
        inventory["count"] = 99
        with self.assertRaises(MaterialError):
            m.validate_inventory(inventory)
        inventory = copy.deepcopy(original)
        inventory["digest"] = "0" * 64
        with self.assertRaises(MaterialError):
            m.validate_inventory(inventory)

    def test_split_inventory_windows_and_rejoins_text(self) -> None:
        text = "0123456789abcdef"
        inventory = m.build_inventory([{"id": "prompt", "kind": "text", "text": text}], chunk_chars=5)
        chunks = inventory["chunks"]
        self.assertEqual([c["id"] for c in chunks], ["prompt#1", "prompt#2", "prompt#3", "prompt#4"])
        self.assertEqual("".join(c["text"] for c in chunks), text)
        for chunk in chunks:
            self.assertEqual(chunk["sha256"], hashlib.sha256(chunk["text"].encode("utf-8")).hexdigest())

    def test_split_inventory_skips_binary_entries(self) -> None:
        inventory = _inv([{"id": "shot", "kind": "image", "bytes": b"xyz"}])
        self.assertEqual(inventory["chunks"], [])

    def test_inventory_digest_uses_kind(self) -> None:
        text = {"id": "a", "text": "same"}
        first = m.build_inventory([dict(text, kind="text")])
        second = m.build_inventory([dict(text, kind="quote")])
        self.assertNotEqual(first["digest"], second["digest"])


class AuthorizationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.inventory = _inv()

    def test_build_authorization_binds_inventory(self) -> None:
        auth = m.build_authorization(self.inventory, ["prompt"], approved_by="user", authorized_at="2026-01-01T00:00:00Z")
        self.assertEqual(auth["inventory_digest"], self.inventory["digest"])
        self.assertEqual(auth["allowed"], ["prompt"])
        self.assertEqual(auth["allowed_entries"][0]["sha256"], self.inventory["entries"][0]["sha256"])
        self.assertEqual(auth["denied_count"], 2)
        self.assertEqual(auth["decision"], "approved")

    def test_authorization_does_not_copy_material_text(self) -> None:
        auth = m.build_authorization(self.inventory, ["prompt", "quote"])
        self.assertNotIn("hello material", json.dumps(auth))
        self.assertNotIn("quoted line", json.dumps(auth))

    def test_verify_authorization_ok(self) -> None:
        auth = m.build_authorization(self.inventory, ["prompt"])
        report = m.verify_authorization(auth, self.inventory)
        self.assertTrue(report["ok"])
        self.assertEqual(report["allowed"], ["prompt"])
        self.assertEqual(report["denied"], ["quote", "shot"])

    def test_verify_authorization_rejects_changed_inventory(self) -> None:
        auth = m.build_authorization(self.inventory, ["prompt"])
        changed = m.build_inventory(
            [
                {"id": "prompt", "kind": "text", "text": "hello material\n"},
                {"id": "shot", "kind": "image", "bytes": b"\x89PNG fake bytes"},
                {"id": "quote", "kind": "quote", "text": "quoted line\n"},
                {"id": "new", "kind": "text", "text": "new material"},
            ]
        )
        report = m.verify_authorization(auth, changed)
        self.assertFalse(report["ok"])
        self.assertIn("inventory_changed", report["reasons"])

    def test_verify_authorization_requires_approved_decision(self) -> None:
        pending = m.build_authorization(self.inventory, ["prompt"], decision="pending")
        report = m.verify_authorization(pending, self.inventory)
        self.assertFalse(report["ok"])
        self.assertIn("not_approved", report["reasons"])
        self.assertTrue(m.verify_authorization(pending, self.inventory, require_approved=False)["ok"])

    def test_build_authorization_rejects_unknown_id(self) -> None:
        with self.assertRaises(MaterialError):
            m.build_authorization(self.inventory, ["nope"])

    def test_verify_authorization_rejects_tampering(self) -> None:
        auth = m.build_authorization(self.inventory, ["prompt"])
        auth["allowed"].append("shot")
        report = m.verify_authorization(auth, self.inventory)
        self.assertFalse(report["ok"])
        self.assertIn("invalid_authorization", report["reasons"])

    def test_authorization_allows(self) -> None:
        auth = m.build_authorization(self.inventory, ["prompt"])
        self.assertTrue(m.authorization_allows(auth, self.inventory, "prompt"))
        self.assertFalse(m.authorization_allows(auth, self.inventory, "quote"))

    def test_validate_authorization_with_inventory_rejects_other_inventory(self) -> None:
        auth = m.build_authorization(self.inventory, ["prompt"])
        other = m.build_inventory([{"id": "x", "text": "x"}])
        with self.assertRaises(MaterialError):
            m.validate_authorization(auth, other)

    def test_destination_change_invalidates_authorization(self) -> None:
        auth = m.build_authorization(self.inventory, ["prompt"], destination="https://api.example.invalid/v1")
        self.assertTrue(m.verify_authorization(auth, self.inventory, destination="https://api.example.invalid/v1")["ok"])
        report = m.verify_authorization(auth, self.inventory, destination="https://other.invalid/v1")
        self.assertFalse(report["ok"])
        self.assertIn("destination_mismatch", report["reasons"])


class PatchSummaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="relay-material-test-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def _manifest(self, name: str, files: dict[str, str]) -> dict:
        root = self.tmp / name
        root.mkdir(parents=True)
        for rel, text in files.items():
            target = root.joinpath(*rel.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        return ws.content_manifest(root)

    def _summary(self) -> tuple[dict, dict, dict]:
        expected = self._manifest("before", {"a.txt": "old\n", "gone.txt": "x\n"})
        actual = self._manifest("after", {"a.txt": "new\n", "b.txt": "new file\n"})
        diff = ws.manifest_diff(expected, actual)
        by_path = {item["path"]: item for item in actual["files"]}
        changed = [by_path[path] for path in diff["changed"]]
        summary = m.build_patch_summary(
            changed,
            added=diff["added"],
            removed=diff["removed"],
            base="turn-1",
            pre_manifest=expected,
            post_manifest=actual,
        )
        return summary, expected, actual

    def test_build_and_verify_summary_against_manifests(self) -> None:
        summary, expected, actual = self._summary()
        self.assertEqual(summary["added"], ["b.txt"])
        self.assertEqual(summary["removed"], ["gone.txt"])
        report = m.verify_patch_summary(summary, expected=expected, actual=actual)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["changed"], ["a.txt"])

    def test_verify_summary_detects_wrong_expected_manifest(self) -> None:
        summary, expected, actual = self._summary()
        other = self._manifest("other", {"a.txt": "other\n"})
        report = m.verify_patch_summary(summary, expected=other, actual=actual)
        self.assertFalse(report["ok"])
        self.assertIn("expected_digest_mismatch", report["reasons"])

    def test_verify_summary_detects_missing_changed_path(self) -> None:
        summary, expected, actual = self._summary()
        summary = m.build_patch_summary(
            [],
            added=summary["added"],
            removed=summary["removed"],
            base="turn-1",
            pre_manifest=expected,
            post_manifest=actual,
        )
        report = m.verify_patch_summary(summary, expected=expected, actual=actual)
        self.assertFalse(report["ok"])
        self.assertIn("changed_paths_mismatch", report["reasons"])

    def test_validate_patch_summary_rejects_tampering(self) -> None:
        summary, _, _ = self._summary()
        summary["changed"][0]["sha256"] = "0" * 64
        with self.assertRaises(MaterialError):
            m.validate_patch_summary(summary)

    def test_bind_patch_summary_and_verify_patch_blob(self) -> None:
        summary, _, _ = self._summary()
        bound = m.bind_patch_summary(summary, patch_text="diff --git a/x b/x\n")
        digest = hashlib.sha256(b"diff --git a/x b/x\n").hexdigest()
        self.assertEqual(bound["patch_sha256"], digest)
        self.assertEqual(bound["patch_size"], len("diff --git a/x b/x\n"))
        self.assertTrue(m.verify_patch_summary(bound, patch_blob="diff --git a/x b/x\n", require_bound=True)["ok"])
        bad = m.verify_patch_summary(bound, patch_blob="different patch\n")
        self.assertFalse(bad["ok"])
        self.assertIn("patch_mismatch", bad["reasons"])

    def test_bind_patch_summary_refuses_rebinding(self) -> None:
        summary, _, _ = self._summary()
        bound = m.bind_patch_summary(summary, patch_text="one")
        with self.assertRaises(MaterialError):
            m.bind_patch_summary(bound, patch_text="two")

    def test_unbound_summary_fails_require_bound(self) -> None:
        summary, _, _ = self._summary()
        report = m.verify_patch_summary(summary, require_bound=True)
        self.assertFalse(report["ok"])
        self.assertIn("patch_not_bound", report["reasons"])

    def test_patch_summary_digest_is_order_independent(self) -> None:
        expected = self._manifest("o-before", {"a.txt": "old\n"})
        actual = self._manifest("o-after", {"a.txt": "new\n"})
        changed = [item for item in actual["files"] if item["path"] == "a.txt"]
        first = m.build_patch_summary(changed, pre_manifest=expected, post_manifest=actual)
        second = m.build_patch_summary(list(reversed(changed)), pre_manifest=expected, post_manifest=actual)
        self.assertEqual(first["digest"], second["digest"])

    def test_patch_summary_is_compact_and_contains_no_patch_text(self) -> None:
        summary, _, _ = self._summary()
        text = json.dumps(summary)
        self.assertNotIn("diff --git", text)
        self.assertNotIn("new file\n", text)

    def test_verify_summary_detects_wrong_actual_manifest(self) -> None:
        summary, expected, _ = self._summary()
        other = self._manifest("wrong-actual", {"a.txt": "not the same\n"})
        report = m.verify_patch_summary(summary, expected=expected, actual=other)
        self.assertFalse(report["ok"])
        self.assertIn("actual_digest_mismatch", report["reasons"])


class ReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.inventory = _inv()

    def test_review_without_authorization_is_not_ready(self) -> None:
        report = m.review(self.inventory)
        self.assertEqual(report["state"], "pending")
        self.assertFalse(report["ok"])
        self.assertIn("authorization_required", report["reasons"])

    def test_review_is_never_approved_by_itself(self) -> None:
        auth = m.build_authorization(self.inventory, ["prompt"])
        report = m.review(self.inventory, auth)
        self.assertEqual(report["state"], "pending")
        self.assertTrue(report["ok"])
        self.assertNotEqual(report["state"], "approved")

    def test_review_reports_bad_authorization(self) -> None:
        auth = m.build_authorization(self.inventory, ["prompt"], decision="pending")
        report = m.review(self.inventory, auth)
        self.assertFalse(report["ok"])
        self.assertIn("not_approved", report["reasons"])

    def test_review_with_summary_stays_pending(self) -> None:
        auth = m.build_authorization(self.inventory, ["prompt"])
        summary = m.build_patch_summary([])
        report = m.review(self.inventory, auth, summary=summary)
        self.assertEqual(report["state"], "pending")
        self.assertTrue(report["ok"])
        self.assertNotEqual(report["state"], "approved")

    def test_review_reports_unbound_summary_with_patch_blob(self) -> None:
        auth = m.build_authorization(self.inventory, ["prompt"])
        summary = m.build_patch_summary([])
        report = m.review(self.inventory, auth, summary=summary, patch_blob=b"patch")
        self.assertFalse(report["ok"])
        self.assertIn("patch_not_bound", report["reasons"])

    def test_review_invalid_inventory(self) -> None:
        report = m.review({"version": 0})
        self.assertFalse(report["ok"])
        self.assertIn("invalid_inventory", report["reasons"])



class PermissionPolicyTests(unittest.TestCase):
    def test_only_explicit_allow_is_open(self) -> None:
        self.assertTrue(m.permission_granted("allowed"))
        self.assertTrue(m.permission_granted("approved"))
        self.assertTrue(m.permission_granted(True))

    def test_unknown_permission_is_closed(self) -> None:
        for value in (None, "", "unknown", "maybe", 0, 1, object()):
            with self.subTest(value=value):
                self.assertFalse(m.permission_granted(value))
                self.assertEqual(m.permission_state(value), m.PERMISSION_UNKNOWN)

    def test_denied_permission_is_blocked(self) -> None:
        self.assertEqual(m.permission_state("denied"), m.PERMISSION_BLOCKED)
        self.assertFalse(m.permission_granted(False))


if __name__ == "__main__":
    unittest.main()
