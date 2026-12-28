"""Offline tests for the read-only 24h retention display."""

import json
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from relay import dashboard, ledger, retention
from relay.store import Store

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "web" / "dashboard.js"
START_MARKER = "// ---- retention-helpers:start"
END_MARKER = "// ---- retention-helpers:end"

NODE_HARNESS = r"""
'use strict';
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const block = fs.readFileSync(0, 'utf8');
const prelude = [
  "function E(tag, cls, text) { return {tag: tag, cls: cls, text: text, children: [], append: function () { for (var i = 0; i < arguments.length; i++) this.children.push(arguments[i]); }}; }",
  "function kvList(pairs) { return {kind: 'kv', pairs: pairs}; }",
  "function ts(v) { return 'TS:' + v; }",
].join('\n');
function makeApi() {
  const ctx = {};
  vm.createContext(ctx);
  vm.runInContext(prelude + '\n' + block + '\n; globalThis.__api = {retentionView: retentionView, retentionSection: retentionSection};', ctx, {timeout: 5000});
  return ctx.__api;
}
const api = makeApi();
const plain = (x) => JSON.parse(JSON.stringify(x));
let checks = 0;

// 1. old records: no field / null / junk => nothing to render.
{
  for (const raw of [undefined, null, '', 0, false, 'legacy', [], 12]) {
    assert.strictEqual(api.retentionView(raw), null);
    assert.strictEqual(api.retentionSection(raw), null);
  }
  checks += 1;
}

// 2. retained: label, expiry epoch seconds, history flag, no auto-restore promise.
{
  const v = api.retentionView({state: 'retained', expires_at: 1800000000, has_history: true});
  assert.strictEqual(v.state, 'retained');
  assert.strictEqual(v.stateLabel, '保留中');
  assert.strictEqual(v.expiresText, 'TS:1800000000');
  assert.strictEqual(v.historyText, '已保留');
  assert.ok(v.note.includes('不会自动续跑'));
  assert.ok(!v.note.includes('可自动恢复'));
  const missing = api.retentionView({state: 'retained', expires_at: null, has_history: false});
  assert.strictEqual(missing.expiresText, '—');
  assert.strictEqual(missing.historyText, '未保留');
  checks += 1;
}

// 3. active: countdown has not started.
{
  const v = api.retentionView({state: 'active', expires_at: 1800000000, has_history: true});
  assert.strictEqual(v.stateLabel, '进行中 · 尚未起算');
  assert.strictEqual(v.expiresText, '尚未起算');
  checks += 1;
}

// 4. expired / cleanup_pending / unavailable are labelled without claims.
{
  const e = api.retentionView({state: 'expired', expires_at: 1800000000, has_history: false});
  assert.strictEqual(e.stateLabel, '已过期');
  assert.strictEqual(e.historyText, '未保留');
  assert.ok(e.note.includes('已清理'));
  const c = api.retentionView({state: 'cleanup_pending', expires_at: 1800000000, has_history: false});
  assert.strictEqual(c.stateLabel, '待清理');
  const u = api.retentionView({state: 'unavailable', expires_at: 1800000000, has_history: true});
  assert.strictEqual(u.stateLabel, '暂不可用');
  assert.strictEqual(u.expiresText, '—');
  assert.strictEqual(u.historyText, '未知');
  checks += 1;
}

// 5. only the three agreed fields are read; unknown values are never echoed.
{
  const poison = 'SENTINEL_SHOULD_NOT_APPEAR_77e1';
  const v = api.retentionView({
    state: poison, expires_at: poison, has_history: poison,
    path: poison, detail: poison, raw: {nested: poison}, stateLabel: poison,
  });
  assert.strictEqual(v.state, 'unavailable');
  assert.strictEqual(JSON.stringify(v).includes(poison), false);
  const kept = api.retentionView({
    state: 'retained', expires_at: 7, has_history: true, path: poison, raw: poison,
  });
  assert.strictEqual(JSON.stringify(kept).includes(poison), false);
  checks += 1;
}

// 6. malformed expires_at is hidden rather than rendered as a weird date.
{
  for (const stamp of [true, -1, 1.5, '1800000000', NaN, Infinity, null]) {
    assert.strictEqual(api.retentionView({state: 'retained', expires_at: stamp, has_history: true}).expiresText, '—');
  }
  assert.strictEqual(api.retentionView({state: 'retained', expires_at: 1800000000, has_history: true}).expiresText, 'TS:1800000000');
  checks += 1;
}

// 7. DOM builder: title + three rows only from whitelist.
{
  const sec = api.retentionSection({state: 'retained', expires_at: 1800000000, has_history: true, secret: 'SENTINEL_X'});
  assert.ok(sec);
  assert.strictEqual(sec.children[0].tag, 'h3');
  assert.strictEqual(sec.children[0].text, '24 小时冷静期');
  assert.deepStrictEqual(plain(sec.children[1].pairs), [
    ['状态', '保留中'], ['到期时刻', 'TS:1800000000'], ['原线程记录', '已保留'],
  ]);
  assert.ok(sec.children[2].text.includes('不会自动续跑'));
  assert.strictEqual(JSON.stringify(sec).includes('SENTINEL_X'), false);
  assert.strictEqual(api.retentionSection(null), null);
  checks += 1;
}

process.stdout.write(JSON.stringify({ok: true, checks: 7}));
"""


def helper_source() -> str:
    source = DASHBOARD.read_text(encoding="utf-8")
    start = source.index(START_MARKER)
    start = source.index("\n", start) + 1
    end = source.index(END_MARKER, start)
    return source[start:end]


def fake_retention(public_status):
    return mock.patch.object(retention, 'public_status', public_status)


class DashboardRetentionBackendTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "state"
        self.store = Store(self.root)

    def claim(self, run="retention-run", task="retention-task", ordinal=1):
        with self.store.tx() as db:
            return ledger.on_claim(db, run, task, ordinal)

    def test_retained_status_is_whitelisted(self):
        sid = self.claim()
        seen = []

        def public_status(root, session_id):
            seen.append((root, session_id))
            return {
                "state": "retained",
                "expires_at": 1800000000,
                "has_history": True,
                "path": "/secret/retention.json",
                "detail": "SENTINEL_RAW_STATUS",
                "note": "SENTINEL_RAW_STATUS",
            }

        with fake_retention(public_status):
            detail = dashboard.session_detail(self.root, sid)

        self.assertTrue(detail["found"])
        self.assertEqual(detail["retention"], {
            "state": "retained", "expires_at": 1800000000, "has_history": True,
        })
        self.assertEqual(set(detail["retention"]), {"state", "expires_at", "has_history"})
        self.assertEqual(seen, [(self.root, sid)])
        blob = json.dumps(detail, ensure_ascii=False)
        self.assertNotIn("SENTINEL_RAW_STATUS", blob)
        self.assertNotIn("/secret/retention.json", blob)

    def test_all_agreed_states_pass_through(self):
        sid = self.claim()
        for state in ("active", "retained", "expired", "cleanup_pending", "unavailable"):
            with self.subTest(state=state):
                with fake_retention(lambda root, session_id, value=state: {
                        "state": value, "expires_at": 1800000000, "has_history": True}):
                    detail = dashboard.session_detail(self.root, sid)
                self.assertEqual(detail["retention"], {
                    "state": state, "expires_at": 1800000000, "has_history": state == "retained",
                })

    def test_none_status_is_old_record_and_stays_null(self):
        sid = self.claim()
        with fake_retention(lambda root, session_id: None):
            detail = dashboard.session_detail(self.root, sid)
        self.assertTrue(detail["found"])
        self.assertIn("retention", detail)
        self.assertIsNone(detail["retention"])

    def test_malformed_status_never_echoes_unknown_values(self):
        sid = self.claim()
        poison = "SENTINEL_SHOULD_NOT_ECHO_9f3a"
        raw = {"state": poison, "expires_at": poison, "has_history": poison,
               "path": "/secret/" + poison, "raw": poison}
        with fake_retention(lambda root, session_id: raw):
            detail = dashboard.session_detail(self.root, sid)
        self.assertEqual(detail["retention"], {
            "state": "unavailable", "expires_at": None, "has_history": False,
        })
        self.assertNotIn(poison, json.dumps(detail, ensure_ascii=False))

        for bad in ("oops", 7, [], True):
            with self.subTest(bad=repr(bad)):
                with fake_retention(lambda root, session_id, value=bad: value):
                    got = dashboard.session_detail(self.root, sid)["retention"]
                self.assertEqual(got, {
                    "state": "unavailable", "expires_at": None, "has_history": False,
                })

        with fake_retention(lambda root, session_id: {"state": "retained"}):
            got = dashboard.session_detail(self.root, sid)["retention"]
        self.assertEqual(got, {"state": "retained", "expires_at": None, "has_history": False})

        for expires in (True, -1, 1.5, "1800000000", 10**30):
            with self.subTest(expires=repr(expires)):
                with fake_retention(lambda root, session_id, value=expires: {
                        "state": "retained", "expires_at": value, "has_history": 1}):
                    got = dashboard.session_detail(self.root, sid)["retention"]
                self.assertEqual(got, {"state": "retained", "expires_at": None, "has_history": False})

    def test_public_status_exception_is_unavailable(self):
        sid = self.claim()

        def boom(root, session_id):
            raise RuntimeError("SENTINEL_BOOM /secret/path")

        with fake_retention(boom):
            detail = dashboard.session_detail(self.root, sid)
        self.assertEqual(detail["retention"], {
            "state": "unavailable", "expires_at": None, "has_history": False,
        })
        self.assertNotIn("SENTINEL_BOOM", json.dumps(detail, ensure_ascii=False))

    def test_real_lifecycle_does_not_expose_paths_or_thread_contents(self):
        sid = self.claim()
        self.assertIsNone(dashboard.session_detail(self.root, sid)["retention"])
        info = retention.register(self.store, sid)
        active = dashboard.session_detail(self.root, sid)["retention"]
        self.assertEqual(active, dict(state="active", expires_at=None, has_history=False))
        now = int(time.time())
        with mock.patch.object(retention, '_inspect', return_value=None):
            retention.finish(self.store, sid, now=now)
        detail = dashboard.session_detail(self.root, sid)
        self.assertEqual(detail["retention"], dict(state="retained", expires_at=now + 86400, has_history=False))
        self.assertNotIn(str(info["live"]), json.dumps(detail))


class DashboardRetentionJSTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = shutil.which("node")

    def test_dashboard_js_syntax(self):
        if not self.node:
            self.skipTest("node is not installed")
        proc = subprocess.run(
            [self.node, "--check", str(DASHBOARD)],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_retention_helpers_with_synthetic_records(self):
        if not self.node:
            self.skipTest("node is not installed")
        block = helper_source()
        self.assertIn("retentionView", block)
        proc = subprocess.run(
            [self.node, "-e", NODE_HARNESS],
            input=block, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout.strip())
        self.assertEqual(result, {"ok": True, "checks": 7})

    def test_session_detail_uses_retention_section(self):
        source = DASHBOARD.read_text(encoding="utf-8")
        self.assertIn("retentionSection(d.retention)", source)
        self.assertIn("24 小时冷静期", source)
        self.assertIn("尚未起算", source)


if __name__ == "__main__":
    unittest.main()
