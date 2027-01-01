"""Offline checks for the read-only judgment-sync display helpers."""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "web" / "dashboard.js"
INDEX = ROOT / "web" / "index.html"
START_MARKER = "// ---- judgment-helpers:start"
END_MARKER = "// ---- judgment-helpers:end"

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
  "function tagNode(text, cls) { return {tag: 'span', cls: ('dtag ' + (cls || '')).trim(), text: text, children: [], append: function () {}}; }",
].join('\n');
const ctx = {};
vm.createContext(ctx);
vm.runInContext(prelude + '\n' + block + '\n; globalThis.__api = {judgmentSyncView: judgmentSyncView, judgmentSection: judgmentSection, judgmentListText: judgmentListText, judgmentAccountView: judgmentAccountView, judgmentErrorText: judgmentErrorText, judgmentReasonAdvice: judgmentReasonAdvice};', ctx, {timeout: 5000});
const api = ctx.__api;
let checks = 0;

// 1. null / junk / unknown states never render as a verdict.
{
  for (const raw of [undefined, null, '', 'pending', [], 12]) {
    assert.strictEqual(api.judgmentSyncView(raw), null);
    assert.strictEqual(api.judgmentSection(raw, {}), null);
  }
  assert.strictEqual(api.judgmentSyncView({state: 'SENTINEL_STATE'}), null);
  assert.strictEqual(api.judgmentSyncView({state: 'toString'}), null);
  checks += 1;
}

// 2. all eight agreed states and their safe labels.
{
  const labels = {
    pending: '待判', unmatched: '暂未找到', ambiguous: '待核对', error: '查询失败',
    expired: '超过回查期', passed: '合格', failed: '未通过', excluded: '不计入',
  };
  for (const state of Object.keys(labels)) {
    const v = api.judgmentSyncView({state: state});
    assert.strictEqual(v.state, state);
    assert.strictEqual(v.stateLabel, labels[state]);
  }
  checks += 1;
}

// 3. integer fields are strict; unknown extra values are not echoed.
{
  const poison = 'SENTINEL_SHOULD_NOT_APPEAR_77e1';
  const v = api.judgmentSyncView({
    state: 'passed', checked_at: 1700000000, recorded_at: 1699990000,
    user_turns: 7, assistant_turns: 90, match: 'minute_turns', reason: '轮数一致',
    path: poison, raw: poison, detail: poison,
  });
  assert.strictEqual(v.checked_at, 1700000000);
  assert.strictEqual(v.recorded_at, 1699990000);
  assert.strictEqual(v.user_turns, 7);
  assert.strictEqual(v.assistant_turns, 90);
  assert.strictEqual(v.match, 'minute_turns');
  const early = api.judgmentSyncView({state:'passed', phase:'check', match:'settlement_turns'});
  assert.strictEqual(early.phase, '请检查');
  assert.strictEqual(early.match, 'settlement_turns');
  assert.strictEqual(JSON.stringify(v).includes(poison), false);
  for (const bad of [true, false, -1, 1.5, '5', null, undefined, NaN, Infinity]) {
    const b = api.judgmentSyncView({state: 'passed', checked_at: bad, recorded_at: bad,
      user_turns: bad, assistant_turns: bad, match: bad});
    assert.strictEqual(b.checked_at, null);
    assert.strictEqual(b.recorded_at, null);
    assert.strictEqual(b.user_turns, null);
    assert.strictEqual(b.assistant_turns, null);
    assert.strictEqual(b.match, null);
  }
  checks += 1;
}

// 4. The list keeps both platform counts and the processing phase.
{
  const v = api.judgmentSyncView({state: 'passed', checked_at: 1700000000,
    recorded_at: 1699990000, user_turns: 7, assistant_turns: 90,
    match: 'minute_turns', phase: 'cooling', reason: '轮数一致'});
  const text = api.judgmentListText(v);
  assert.ok(text.includes('平台用户轮数 7'));
  assert.ok(text.includes('平台助手轮数 90'));
  assert.ok(text.includes('冷静期内'));
  assert.ok(text.includes('查询 TS:1700000000'));
  assert.ok(text.includes('轮数一致'));
  assert.ok(api.judgmentListText(api.judgmentSyncView({state: 'ambiguous'})).includes('重复'));
  assert.strictEqual(api.judgmentSyncView({state:'pending',phase:'constructor'}).phase, '');
  checks += 1;
}

// 5. the detail section keeps platform and local counts apart, and says 查询时间.
{
  const sec = api.judgmentSection({state: 'ambiguous', checked_at: 1700000000,
    recorded_at: 1699990000, user_turns: 7, assistant_turns: 90,
    match: null, reason: '轮数接近', secret: 'SENTINEL_X'},
    {auto_delivered: 2, auto_expected: 2, human_replies: 3});
  assert.ok(sec);
  assert.strictEqual(sec.children[0].text, '平台判卷回查');
  const kv = sec.children.find((c) => c.kind === 'kv');
  const pairs = kv.pairs;
  const asText = JSON.stringify(pairs);
  assert.ok(asText.includes('平台用户轮数'));
  assert.ok(asText.includes('平台助手轮数'));
  assert.ok(asText.includes('查询时间'));
  assert.ok(asText.includes('TS:1700000000'));
  assert.ok(asText.includes('本地主控'));
  assert.ok(asText.includes('2/2'));
  assert.ok(asText.includes('真人回复'));
  assert.ok(asText.includes('3'));
  assert.ok(asText.includes('尚未匹配到唯一记录'));
  assert.ok(!asText.includes('判定时间'));
  assert.strictEqual(JSON.stringify(sec).includes('SENTINEL_X'), false);
  assert.ok(sec.children[sec.children.length - 1].text.includes('本机读取明细的时刻'));
  const match = api.judgmentSection({state: 'passed', match: 'minute_turns',
    phase:'confirmation',settled_at:1700000000}, {});
  assert.ok(JSON.stringify(match).includes('按录制分钟与轮数唯一匹配'));
  assert.ok(JSON.stringify(match).includes('平台结算时间'));
  assert.ok(JSON.stringify(match).includes('待确认'));
  checks += 1;
}

// 6. account status text covers pending count, next time / no task, and errors.
{
  let v = api.judgmentAccountView({judgment_minutes: 5, judgment_pending: 3,
    judgment_next_at: 1800000000, judgment_error: ''});
  assert.ok(v.text.includes('待查 3 条'));
  assert.ok(v.text.includes('下一次 TS:1800000000'));
  v = api.judgmentAccountView({judgment_minutes: 5, judgment_pending: 0,
    judgment_next_at: null, judgment_error: ''});
  assert.ok(v.text.includes('待查 0 条'));
  assert.ok(v.text.includes('无任务'));
  v = api.judgmentAccountView({judgment_minutes: 0, judgment_pending: 2,
    judgment_next_at: null, judgment_error: ''});
  assert.ok(v.text.includes('定时已关闭'));
  v = api.judgmentAccountView({judgment_minutes: 5, judgment_pending: 2,
    judgment_next_at: null, judgment_error: 'detail_unavailable'});
  assert.ok(v.text.includes('暂无下次查询时间'));
  assert.ok(v.errorText.length > 0);
  assert.strictEqual(api.judgmentErrorText('needs_interactive_login').includes('登录'), true);
  assert.strictEqual(api.judgmentErrorText('failed').length > 0, true);
  assert.strictEqual(api.judgmentErrorText(''), '');
  assert.strictEqual(api.judgmentAccountView(null), null);
  assert.ok(api.judgmentAccountView({judgment_pending: 1, state:'running'}).text.includes('正在查询'));
  assert.ok(api.judgmentAccountView({judgment_pending: 1, judgment_error:'needs_interactive_login'}).text.includes('登录后继续'));
  checks += 1;
}

// 7. the new reason is shown with a short handling suggestion; unknown reasons stay quiet.
{
  const reason = '思考设置或回复信息不完整';
  const v = api.judgmentSyncView({state: 'excluded', reason: reason});
  assert.strictEqual(v.reason, reason);
  const listText = api.judgmentListText(v);
  assert.ok(listText.includes(reason));
  assert.ok(listText.includes('处理建议'));
  assert.ok(listText.includes('核对思考设置'));
  const sec = api.judgmentSection({state: 'excluded', reason: reason}, {});
  const asText = JSON.stringify(sec);
  assert.ok(asText.includes('核对思考设置'));
  assert.ok(asText.includes('不要续接'));
  assert.strictEqual(api.judgmentReasonAdvice('SENTINEL_REASON'), '');
  assert.strictEqual(api.judgmentSection({state: 'excluded', reason: 'SENTINEL_REASON'}, {}) &&
    JSON.stringify(api.judgmentSection({state: 'excluded', reason: 'SENTINEL_REASON'}, {})).includes('处理建议'), false);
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


class JudgmentUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = shutil.which("node")

    def test_dashboard_js_syntax(self):
        if not self.node:
            self.skipTest("node is not installed")
        proc = subprocess.run([self.node, "--check", str(DASHBOARD)],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_judgment_helpers_with_synthetic_records(self):
        if not self.node:
            self.skipTest("node is not installed")
        block = helper_source()
        self.assertIn("judgmentSyncView", block)
        proc = subprocess.run([self.node, "-e", NODE_HARNESS], input=block,
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout.strip()), {"ok": True, "checks": 7})

    def test_account_form_has_judgment_dropdown_and_hints(self):
        html = INDEX.read_text(encoding="utf-8")
        self.assertIn('id="judgmentAuto"', html)
        self.assertIn('id="judgmentMeta"', html)
        self.assertIn('id="judgmentNotice"', html)
        self.assertIn('会话结束后查判卷', html)
        self.assertIn('仅有待查会话时定时查', html)
        self.assertIn('最多 7 天', html)
        self.assertIn('立即获取会同时核对', html)
        section = html.split('id="judgmentAuto"', 1)[1].split('</select>', 1)[0]
        self.assertEqual(re.findall(r'<option value="(\d+)"', section),
                         ['0', '1', '5', '15', '30', '60'])
        self.assertTrue(re.search(r'<option value="5"[^>]*selected', section))
        self.assertIn('id="accountAuto"', html)

    def test_lists_and_detail_read_judgment_sync(self):
        source = DASHBOARD.read_text(encoding="utf-8")
        self.assertIn("judgmentSyncView(s.judgment_sync)", source)
        self.assertIn("judgmentSection(d.judgment_sync, d.interventions)", source)
        self.assertIn("judgmentAccountView(accountSync)", source)
        self.assertIn("judgment_minutes: judgment", source)
        for label in ("待判", "暂未找到", "待核对", "查询失败", "超过回查期",
                      "合格", "未通过", "不计入"):
            self.assertIn(label, source)


if __name__ == "__main__":
    unittest.main()
