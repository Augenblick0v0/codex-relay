"""Offline, synthetic checks for the T01 adaptive-dispatch settings and UI."""
import json
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

from relay import settings, webconfig

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / 'deploy' / 'relay.toml'
INDEX = ROOT / 'web' / 'index.html'
APP = ROOT / 'web' / 'app.js'
DASHBOARD = ROOT / 'web' / 'dashboard.js'


class AdaptiveSettingsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.config = self.directory / 'relay.toml'
        self.config.write_text(DEPLOY.read_text(encoding='utf-8'), encoding='utf-8')

    def read(self):
        return webconfig.read_config(self.directory)

    def save(self, **changed):
        state = self.read()
        values = {**state['values'], **changed}
        return webconfig.save_config(self.directory, values, state['version'], True)

    def test_defaults_and_max_effort_contract(self):
        self.assertIn('xhigh', settings.EFFORTS)
        self.assertEqual(settings.EFFORTS[-1], 'max')
        self.assertEqual(settings.DEFAULTS['degraded_reasoning_effort'], 'max')
        for field in ('follow_platform', 'auto_start', 'ability_check'):
            self.assertIs(settings.DEFAULTS[field], False)
        for field in ('follow_platform', 'auto_start', 'ability_check'):
            self.assertIn(field, settings.FIELDS)

        parsed = tomllib.loads(DEPLOY.read_text(encoding='utf-8'))
        self.assertEqual(parsed['degraded_reasoning_effort'], 'max')
        for field in ('follow_platform', 'auto_start', 'ability_check'):
            self.assertIs(parsed[field], False)

        # Old configuration files get the new defaults without being read-only.
        legacy = self.read()['values'].copy()
        for field in ('follow_platform', 'auto_start', 'ability_check', 'degraded_reasoning_effort'):
            legacy.pop(field)
        legacy = settings.extract(legacy)
        self.assertIs(legacy['follow_platform'], False)
        self.assertIs(legacy['auto_start'], False)
        self.assertIs(legacy['ability_check'], False)
        self.assertEqual(legacy['degraded_reasoning_effort'], 'max')

    def test_strict_booleans_and_effort_validation(self):
        values = self.read()['values']
        for field in ('follow_platform', 'auto_start', 'ability_check'):
            for bad in (0, 1, 'true', None, []):
                candidate = dict(values, **{field: bad})
                with self.subTest(field=field, bad=bad):
                    with self.assertRaisesRegex(ValueError, '布尔'):
                        settings.validate(candidate)

        for effort in settings.EFFORTS:
            self.assertEqual(settings.validate(dict(values, reasoning_effort=effort))['reasoning_effort'], effort)
            self.assertEqual(settings.validate(dict(values, degraded_reasoning_effort=effort))['degraded_reasoning_effort'], effort)
        for field in ('reasoning_effort', 'degraded_reasoning_effort'):
            with self.assertRaises(ValueError):
                settings.validate(dict(values, **{field: 'ultra'}))

    def test_policy_enabled_only_by_explicit_settings_save(self):
        before=self.read()
        with self.assertRaisesRegex(ValueError,'主控计划自动启动'):
            webconfig.save_config(self.directory,dict(before['values'],auto_start=True),before['version'])
        self.assertEqual(before,self.read())

    def test_webconfig_roundtrip_preserves_existing_and_new_values(self):
        before = self.read()
        self.assertEqual(list(before['values']), list(webconfig.FIELDS))
        self.assertIs(before['values']['follow_platform'], False)
        self.assertIs(before['values']['auto_start'], False)
        self.assertIs(before['values']['ability_check'], False)
        self.assertEqual(before['values']['degraded_reasoning_effort'], 'max')

        updated = self.save(follow_platform=True, auto_start=True, ability_check=True,
                            degraded_reasoning_effort='max')
        self.assertIsInstance(updated['version'], str)
        after = self.read()['values']
        self.assertIs(after['follow_platform'], True)
        self.assertIs(after['auto_start'], True)
        self.assertIs(after['ability_check'], True)
        self.assertEqual(after['degraded_reasoning_effort'], 'max')
        # Existing fields survive the round trip and the file stays valid TOML.
        self.assertEqual(after['model'], before['values']['model'])
        data = tomllib.loads(self.config.read_text(encoding='utf-8'))
        self.assertIs(data['follow_platform'], True)
        self.assertIs(data['auto_start'], True)
        self.assertIs(data['ability_check'], True)
        self.assertEqual(data['degraded_reasoning_effort'], 'max')

    def test_legacy_file_without_new_fields_reads_defaults_and_can_be_saved(self):
        text = DEPLOY.read_text(encoding='utf-8')
        drop = ('follow_platform', 'auto_start', 'ability_check', 'degraded_reasoning_effort')
        lines = [line for line in text.splitlines() if not line.startswith(drop)]
        self.config.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        legacy = self.read()['values']
        self.assertIs(legacy['follow_platform'], False)
        self.assertEqual(legacy['degraded_reasoning_effort'], 'max')
        self.save(follow_platform=True)
        self.assertIs(self.read()['values']['follow_platform'], True)

    def test_ui_has_controls_and_never_renders_old_manual_copy(self):
        index = INDEX.read_text(encoding='utf-8')
        app = APP.read_text(encoding='utf-8')
        dash = DASHBOARD.read_text(encoding='utf-8')
        for name in ('follow_platform', 'auto_start', 'ability_check', 'degraded_reasoning_effort'):
            self.assertIn('id="%s"' % name, index)
        self.assertIn('<option value="max">', index)
        self.assertIn('<option value="xhigh">', index)
        self.assertIn("degraded_reasoning_effort:$", app.replace(' ', ''))
        self.assertIn('syncFollow', app)
        self.assertIn("$('local_limit').disabled=on", app)
        self.assertIn("follow_platform", dash)
        self.assertIn('assessmentView', dash)
        self.assertIn('至少 16 轮', index)
        # Old unconditional "every dispatch needs approval" wording must be gated.
        self.assertIn('dis.auto_start ?', dash)
        self.assertIn('v.auto_start?', app.replace(' ', ''))

    def test_assessment_helper_is_safe_and_renders_required_fields(self):
        block = DASHBOARD.read_text(encoding='utf-8')
        start = block.index('// ---- assessment-helpers:start')
        end = block.index('// ---- assessment-helpers:end')
        source = block[start:end]
        script = r"""
'use strict';
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const block = fs.readFileSync(0, 'utf8');
const ctx = {};
vm.createContext(ctx);
vm.runInContext(block + '\n; globalThis.__api = {assessmentView, assessmentListText};', ctx);
const api = ctx.__api;
assert.strictEqual(api.assessmentView(null), null);
assert.strictEqual(api.assessmentView({grade: 'SENTINEL'}), null);
{
  const partial = api.assessmentView({grade: 'correct', effort: 'ultra', priority: 'normal', programming_calls: -1});
  assert.ok(partial);
  assert.strictEqual(partial.effort, null);
  assert.strictEqual(partial.programming_calls, null);
  assert.strictEqual(partial.grade, 'correct');
}
const v = api.assessmentView({grade: 'correct', effort: 'max', priority: 'important', programming_calls: 16, unknown: 'x'});
assert.ok(v);
assert.strictEqual(v.grade, 'correct');
assert.strictEqual(v.effort, 'max');
assert.strictEqual(v.priority, 'important');
assert.strictEqual(v.programming_calls, 16);
assert.strictEqual(v.gradeLabel, '答对');
assert.ok(!('unknown' in v));
const v2 = api.assessmentView({grade: 'incorrect', effort: 'high', priority: 'normal', programming_calls: 0});
assert.ok(v2);
assert.strictEqual(v2.gradeLabel, '答错');
assert.match(api.assessmentListText(v2), /开发请求 0 次/);
assert.match(api.assessmentListText(v2), /请求档位 高/);
assert.match(api.assessmentListText(v2), /优先级 普通/);
const real = api.assessmentView({grade: 'correct', effort: 'max', effort_counts: {
  assessment:{wire_effort:{max:1}, reported_effort:{xhigh:1}},
  programming:{wire_effort:{max:5, high:0}, reported_effort:{high:1, xhigh:3, PRIVATE_SENTINEL:12, max:'oops'}}
}});
assert.strictEqual(real.checkWire, 'max × 1');
assert.strictEqual(real.checkReported, 'xhigh × 1');
assert.strictEqual(real.workWire, 'max × 5');
assert.strictEqual(real.workReported, 'high × 1、xhigh × 3');
assert.ok(!JSON.stringify(real).includes('PRIVATE_SENTINEL'));
assert.match(api.assessmentListText(real), /上游回报 high × 1、xhigh × 3/);
assert.strictEqual(v2.workReported, '');
console.log(JSON.stringify({ok: true}));
"""
        result = subprocess.run(['node', '-e', script], input=source,
                                text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        self.assertTrue(json.loads(result.stdout.strip())['ok'])


if __name__ == '__main__':
    unittest.main()
