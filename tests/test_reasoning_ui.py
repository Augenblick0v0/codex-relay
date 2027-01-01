"""Offline checks for the read-only reasoning-integrity display helpers."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "web" / "dashboard.js"
INDEX = ROOT / "web" / "index.html"
CSS = ROOT / "web" / "dashboard.css"
START_MARKER = "// ---- reasoning-helpers:start"
END_MARKER = "// ---- reasoning-helpers:end"

NODE_HARNESS = r"""
'use strict';
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const block = fs.readFileSync(0, 'utf8');
const prelude = [
  "function E(tag, cls, text) { return {tag: tag, cls: cls, text: text, children: [], append: function () { for (var i = 0; i < arguments.length; i++) this.children.push(arguments[i]); }}; }",
  "function kvList(pairs) { return {kind: 'kv', pairs: pairs}; }",
  "function tagNode(text, cls) { return {tag: 'span', cls: ('dtag ' + (cls || '')).trim(), text: text, children: [], append: function () {}}; }",
].join('\n');
const ctx = {};
vm.createContext(ctx);
vm.runInContext(prelude + '\n' + block + '\n; globalThis.__api = {reasoningIntegrityView: reasoningIntegrityView, reasoningIntegrityCountsText: reasoningIntegrityCountsText, reasoningIntegrityText: reasoningIntegrityText, reasoningIntegritySection: reasoningIntegritySection};', ctx, {timeout: 5000});
const api = ctx.__api;
let checks = 0;

// 1. all four agreed states have concise labels and tones.
{
  const labels = {verified: '已核对', damaged: '有损坏', unknown: '未知', none: '无引用'};
  const tones = {verified: 'good', damaged: 'bad', unknown: '', none: ''};
  for (const state of Object.keys(labels)) {
    const v = api.reasoningIntegrityView({state: state, items: 2, invalid: state === 'damaged' ? 1 : 0});
    assert.strictEqual(v.state, state);
    assert.strictEqual(v.stateLabel, labels[state]);
    assert.strictEqual(v.tone, tones[state]);
    assert.strictEqual(v.items, 2);
    assert.strictEqual(v.invalid, state === 'damaged' ? 1 : 0);
  }
  checks += 1;
}

// 2. missing input defaults to unknown; unknown values and extra fields are never echoed.
{
  for (const raw of [undefined, null, '', 'verified', [], 12]) {
    const v = api.reasoningIntegrityView(raw);
    assert.strictEqual(v.state, 'unknown');
    assert.strictEqual(v.stateLabel, '未知');
    assert.strictEqual(v.items, null);
    assert.strictEqual(v.invalid, null);
  }
  for (const state of ['SENTINEL_STATE', 'toString', '__proto__']) {
    assert.strictEqual(api.reasoningIntegrityView({state: state}).state, 'unknown');
  }
  const poison = 'SENTINEL_SHOULD_NOT_APPEAR_9a3c';
  const v = api.reasoningIntegrityView({state: 'verified', items: 3, invalid: 0,
    reason: poison, raw: poison, detail: poison, stateText: poison});
  assert.strictEqual(JSON.stringify(v).includes(poison), false);
  for (const bad of [true, false, -1, 1.5, '3', null, undefined, NaN, Infinity,
    Number.MAX_SAFE_INTEGER + 1]) {
    const b = api.reasoningIntegrityView({state: 'verified', items: bad, invalid: bad});
    assert.strictEqual(b.items, null);
    assert.strictEqual(b.invalid, null);
  }
  checks += 1;
}

// 3. counts and combined text show both numbers, and say 未知 when missing.
{
  const v = api.reasoningIntegrityView({state: 'damaged', items: 12, invalid: 3});
  assert.strictEqual(api.reasoningIntegrityCountsText(v), '引用 12 项 · 无效 3 项');
  const text = api.reasoningIntegrityText(v);
  assert.ok(text.includes('有损坏'));
  assert.ok(text.includes('12'));
  assert.ok(text.includes('3'));
  const missing = api.reasoningIntegrityView(undefined);
  assert.strictEqual(api.reasoningIntegrityCountsText(missing), '引用 未知 项 · 无效 未知 项');
  assert.ok(api.reasoningIntegrityText(missing).includes('未知'));
  checks += 1;
}

// 4. the detail section is local-only, always present, and adds a hint only for damage.
{
  const sec = api.reasoningIntegritySection({state: 'verified', items: 4, invalid: 0});
  assert.ok(sec);
  assert.strictEqual(sec.children[0].text, '推理引用本机核对');
  const text = JSON.stringify(sec);
  assert.ok(text.includes('引用项数'));
  assert.ok(text.includes('无效引用'));
  assert.ok(text.includes('4'));
  assert.ok(text.includes('本机检查结果'));
  assert.ok(JSON.stringify(api.reasoningIntegritySection({scope:'archive',state:'damaged',items:1,invalid:1})).includes('含已续接的前段'));
  assert.ok(text.includes('已核对'));
  assert.strictEqual(text.includes('不要续接'), false);
  assert.ok(JSON.stringify(api.reasoningIntegritySection({state: 'damaged', items: 2, invalid: 2}))
    .includes('不要续接'));
  const missing = api.reasoningIntegritySection(undefined);
  assert.ok(missing);
  assert.ok(JSON.stringify(missing).includes('未知'));
  const poison = 'SENTINEL_SHOULD_NOT_APPEAR_e77a';
  const junk = api.reasoningIntegritySection({state: poison, items: poison, invalid: poison, extra: poison});
  assert.strictEqual(JSON.stringify(junk).includes(poison), false);
  checks += 1;
}

process.stdout.write(JSON.stringify({ok: true, checks: checks}));
"""


def helper_source() -> str:
    source = DASHBOARD.read_text(encoding="utf-8")
    start = source.index(START_MARKER)
    start = source.index("\n", start) + 1
    end = source.index(END_MARKER, start)
    return source[start:end]


class ReasoningUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = shutil.which("node")

    def test_dashboard_js_syntax(self):
        if not self.node:
            self.skipTest("node is not installed")
        proc = subprocess.run([self.node, "--check", str(DASHBOARD)],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_reasoning_helpers_with_synthetic_records(self):
        if not self.node:
            self.skipTest("node is not installed")
        block = helper_source()
        self.assertIn("reasoningIntegrityView", block)
        proc = subprocess.run([self.node, "-e", NODE_HARNESS], input=block,
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout.strip()), {"ok": True, "checks": 4})

    def test_lists_detail_and_refresh_read_reasoning_integrity(self):
        source = DASHBOARD.read_text(encoding="utf-8")
        self.assertIn("reasoningIntegrityView(s.reasoning_integrity)", source)
        self.assertIn("reasoningIntegritySection(d.reasoning_integrity)", source)
        self.assertIn("opened.reasoning_integrity || null", source)
        self.assertIn("d?.reasoning_integrity || null", source)
        self.assertIn("reasoningIntegrityCountsText(rv)", source)

    def test_existing_guards_stay_in_place(self):
        source = DASHBOARD.read_text(encoding="utf-8")
        html = INDEX.read_text(encoding="utf-8")
        css = CSS.read_text(encoding="utf-8")
        self.assertIn("judgmentSyncView(s.judgment_sync)", source)
        self.assertIn("judgmentSection(d.judgment_sync, d.interventions)", source)
        self.assertIn("document.addEventListener('relay:logout'", source)
        self.assertIn('name="viewport"', html)
        self.assertIn("@media(max-width:560px)", css)


if __name__ == "__main__":
    unittest.main()
