"""Offline tests for session-detail meta.redactions counts (web/dashboard.js).

The pure helper block between the ``redaction-helpers`` markers is executed in
node's vm; no server, network, or production data is involved.
"""

import json
import shutil
import subprocess
import unittest
from pathlib import Path

from relay import dashboard, transport
from tests.test_core import Fixture
from tests.test_gateway import base_request, request_bytes, response_object

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "web" / "dashboard.js"
START_MARKER = "// ---- redaction-helpers:start"
END_MARKER = "// ---- redaction-helpers:end"

NODE_HARNESS = r"""
'use strict';
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const block = fs.readFileSync(0, 'utf8');
const ctx = {};
vm.createContext(ctx);
vm.runInContext(block + '\n; globalThis.__api = {redactionSummary, redactionSummaryText, redactionSafeRequests};', ctx, {timeout: 5000});
const api = ctx.__api;
const plain = (x) => JSON.parse(JSON.stringify(x));
let checks = 0;

// 1. Synthetic request: JSON-string meta (the shape 主控 writes) renders counts.
{
  const meta = JSON.stringify({
    model: 'synthetic-model',
    redactions: {request: {pii_phone: 2, credential: 1}, response: {pii_email: 1}},
  });
  const summary = api.redactionSummary([{request_id: 'synthetic-1', meta}]);
  assert.deepStrictEqual(plain(summary), {
    rows: [
      {dir: 'request', dirLabel: '发送前过滤', label: '电话号码', count: 2},
      {dir: 'request', dirLabel: '发送前过滤', label: '凭据', count: 1},
      {dir: 'response', dirLabel: '回复处理', label: '邮箱', count: 1},
    ],
    hitRequests: 1,
    shown: 1,
  });
  assert.strictEqual(
    api.redactionSummaryText(summary),
    '本页 1 条请求中有 1 条触发脱敏。同一内容多次处理会分别计数。',
  );
  checks += 2;
}

// 2. meta as an object works too; all nine known rule labels are Chinese.
{
  const bucket = {
    pii_phone: 1, pii_email: 2, pii_national_id: 3, credential: 4,
    bearer_token: 5, signed_url: 6, secret_token: 7, private_key: 8, private_label: 9,
  };
  const summary = api.redactionSummary([{meta: {redactions: {request: bucket}}}]);
  assert.deepStrictEqual(
    plain(summary.rows.map((r) => r.label)),
    ['电话号码', '邮箱', '证件号', '凭据', 'Bearer 令牌', '签名链接', '密钥令牌', '私钥', '保密标记'],
  );
  assert.deepStrictEqual(plain(summary.rows.map((r) => r.count)), [1, 2, 3, 4, 5, 6, 7, 8, 9]);
  assert.strictEqual(summary.rows.every((r) => r.dirLabel === '发送前过滤'), true);
  checks += 1;
}

// 3. Old records (no meta / no redactions / empty list) stay open and show no hint.
{
  const old = [{request_id: 'old-1'}, {request_id: 'old-2', meta: '{}'}];
  assert.strictEqual(api.redactionSummary(old), null);
  assert.strictEqual(api.redactionSummary([{meta: {redactions: null}}]), null);
  assert.strictEqual(api.redactionSummary([]), null);
  assert.strictEqual(api.redactionSummary(null), null);
  assert.strictEqual(api.redactionSummaryText(null), '');
  assert.deepStrictEqual(plain(api.redactionSafeRequests(old)), old);
  checks += 1;
}

// 4. Malformed meta never throws and never produces a hit.
{
  const bad = [
    null, 3, true, [], 'not json', 'null',
    {redactions: null}, {redactions: []}, {redactions: 'oops'},
    {redactions: {request: null}}, {redactions: {request: []}},
    {redactions: {request: {pii_phone: -1, pii_email: 1.5, credential: '2', bearer_token: true, secret_token: null}}},
  ];
  for (const meta of bad) {
    assert.doesNotThrow(() => api.redactionSummary([{meta}]));
    assert.strictEqual(api.redactionSummary([{meta}]), null);
    assert.doesNotThrow(() => api.redactionSafeRequests([{meta}]));
  }
  assert.doesNotThrow(() => api.redactionSummary([null, 'x', 5, []]));
  checks += 1;
}

// 5. Unknown keys, extra fields and raw text are never echoed.
{
  const poison = 'SENTINEL_SHOULD_NOT_APPEAR_9a7f';
  const meta = {
    redactions: {
      request: {pii_phone: 4, unknown_rule_xyz: 99, sample: poison, nested: {raw: poison}},
      response: {credential: 2, hidden_extra: poison},
    },
  };
  const summary = api.redactionSummary([{meta}]);
  const shown = JSON.stringify(summary) + api.redactionSummaryText(summary);
  assert.strictEqual(shown.includes(poison), false);
  assert.strictEqual(shown.includes('unknown_rule_xyz'), false);
  assert.strictEqual(shown.includes('hidden_extra'), false);
  assert.strictEqual(shown.includes('nested'), false);
  assert.deepStrictEqual(plain(summary.rows.map((r) => r.label)), ['电话号码', '凭据']);
  assert.strictEqual(Object.prototype.hasOwnProperty.call(summary.rows[0], 'rule'), false);

  const safe = api.redactionSafeRequests([{request_id: 'p1', meta},
    {meta: '{"redactions":' + poison}, {meta: [poison]}, {meta: JSON.stringify(poison)}]);
  assert.strictEqual(JSON.stringify(safe).includes(poison), false);
  const safeMeta = typeof safe[0].meta === 'string' ? JSON.parse(safe[0].meta) : safe[0].meta;
  assert.strictEqual(Object.prototype.hasOwnProperty.call(safeMeta, 'redactions'), false);
  assert.strictEqual(JSON.stringify(meta).includes('redactions'), true, 'input must not be mutated');
  checks += 1;
}

// 6. String meta is preserved as a string after redactions are stripped.
{
  const meta = JSON.stringify({model: 'm1', redactions: {request: {pii_phone: 1}}});
  const safe = api.redactionSafeRequests([{request_id: 's1', meta}]);
  assert.strictEqual(typeof safe[0].meta, 'string');
  assert.deepStrictEqual(JSON.parse(safe[0].meta), {model: 'm1'});
  checks += 1;
}

// 7. The displayed count is the number of requests actually shown, not a total.
{
  const requests = [{meta: {redactions: {request: {pii_phone: 1}}}}, {}, {}, {}];
  const summary = api.redactionSummary(requests);
  assert.strictEqual(summary.shown, 4);
  const doubled = api.redactionSummary([requests[0], requests[0]]);
  assert.strictEqual(doubled.rows[0].count, 2);
  assert.strictEqual(doubled.hitRequests, 2);
  assert.strictEqual(summary.hitRequests, 1);
  assert.strictEqual(api.redactionSummaryText(summary).includes('本页 4 条请求中有 1 条触发脱敏'), true);
  assert.strictEqual(api.redactionSummaryText(summary).includes('分别计数'), true);
  checks += 1;
}

// 8. DOM builder: no hit -> no node; hit -> title/table only from the whitelist.
{
  const ctx2 = {};
  vm.createContext(ctx2);
  vm.runInContext(
    'function E(tag, cls, text) { return {tag, cls, text, children: [], append: function () { for (var i = 0; i < arguments.length; i++) this.children.push(arguments[i]); }}; }' +
    'function table(cols, rows) { return {kind: "table", cols: cols, rows: rows}; }' +
    'function nfmt(v) { return String(v); }' + '\n' + block +
    '\n; globalThis.__api2 = {redactionSection: redactionSection};',
    ctx2,
  );
  assert.strictEqual(ctx2.__api2.redactionSection([{request_id: 'old'}]), null);
  const sec = ctx2.__api2.redactionSection([{meta: {redactions: {request: {pii_phone: 2}, response: {pii_email: 1}}}}]);
  assert.strictEqual(sec.children[0].text, '脱敏统计');
  assert.strictEqual(sec.children[1].text.includes('本页 1 条请求中有 1 条触发脱敏'), true);
  assert.deepStrictEqual(plain(sec.children[2].cols), ['方向', '类别', '次数']);
  assert.deepStrictEqual(plain(sec.children[2].rows), [['发送前过滤', '电话号码', '2'], ['回复处理', '邮箱', '1']]);
  checks += 1;
}

process.stdout.write(JSON.stringify({ok: true, checks}));
"""


def helper_source() -> str:
    source = DASHBOARD.read_text(encoding="utf-8")
    start = source.index(START_MARKER)
    start = source.index("\n", start) + 1
    end = source.index(END_MARKER, start)
    return source[start:end]


class DashboardLedgerTest(Fixture):
    def test_session_details_use_counts_without_content_or_aliases(self):
        self.submit()
        key = self.db.claim()
        doc = base_request()
        doc.update(model=self.cfg["model"], instructions="contact masked@example.invalid to check")
        reply = response_object()
        reply["output"][0]["content"][0]["text"] = "password: SYNTHETIC_REDACTION_SAMPLE"
        gate = transport.Gate(self.db, key, self.cfg, "fixture",
                              lambda *_: (200, "application/json", json.dumps(reply).encode()))
        self.assertEqual(gate.request(request_bytes(doc))[0], 200)
        detail = dashboard.session_detail(self.db.root, gate.sid)
        self.assertTrue(detail['found'])
        self.assertEqual(len(detail['requests']), 1)
        meta = json.loads(detail['requests'][0]['meta'])
        self.assertEqual(meta['redactions'], {'request': {'pii_email': 1}, 'response': {'credential': 1}})
        for sample in ('masked@example.invalid', 'SYNTHETIC_REDACTION_SAMPLE', 'REDACTED_PII_EMAIL_'):
            self.assertNotIn(sample, json.dumps(detail))


class DashboardRedactionTests(unittest.TestCase):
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

    def test_redaction_helpers_with_synthetic_records(self):
        if not self.node:
            self.skipTest("node is not installed")
        block = helper_source()
        self.assertIn("redactionSummary", block)
        proc = subprocess.run(
            [self.node, "-e", NODE_HARNESS],
            input=block, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout.strip())
        self.assertEqual(result, {"ok": True, "checks": 9})

    def test_session_detail_uses_redaction_helpers(self):
        source = DASHBOARD.read_text(encoding="utf-8")
        self.assertIn("redactionSafeRequests(requests)", source)
        self.assertIn("redactionSection(requests)", source)
        self.assertIn("发送前过滤", source)
        self.assertIn("回复处理", source)
        for rule in (
            "pii_phone", "pii_email", "pii_national_id", "credential", "bearer_token",
            "signed_url", "secret_token", "private_key", "private_label",
        ):
            self.assertIn(rule, source)


if __name__ == "__main__":
    unittest.main()
