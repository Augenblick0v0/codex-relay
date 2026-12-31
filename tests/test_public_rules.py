"""Tests for the pure public-rules parser used by the relay reporting task."""
from __future__ import annotations

from pathlib import Path
import re
import unittest

from relay import public_rules

FIXTURES = Path(__file__).resolve().parent / "fixtures"
RULES_HTML = (FIXTURES / "pirten_public_rules_zh.html").read_text(encoding="utf-8")
TEMPLATE_TXT = (FIXTURES / "pirten_public_template_zh.txt").read_text(encoding="utf-8")


def _permute_columns(html: str) -> str:
    """Shuffle the tier table's columns without changing their meaning."""
    start = html.index('id="quality-tiers"')
    table = re.search(r"<table\b.*?</table>", html[start:], re.S)
    assert table is not None
    block = table.group(0)
    rows = re.findall(r"<tr\b[^>]*>.*?</tr>", block, re.S)
    order = (2, 4, 0, 5, 1, 3)
    new_rows = []
    for row in rows:
        cells = re.findall(r"<t[hd]\b[^>]*>.*?</t[hd]>", row, re.S)
        assert len(cells) == 6
        new_rows.append("<tr>" + "".join(cells[i] for i in order) + "</tr>")
    new_block = "<table>" + "\n".join(new_rows) + "</table>"
    return html[:start] + html[start:].replace(block, new_block, 1)


class PublicRulesTests(unittest.TestCase):
    def test_parse_normalises_the_official_sample(self):
        rules = public_rules.parse_rules(RULES_HTML)
        self.assertIsNotNone(rules)
        assert rules is not None
        self.assertEqual(rules["schema"], "pirten-public-rules/v1")
        self.assertTrue(rules["tiers_enabled"])
        self.assertEqual(rules["dedupe_window"], 50)
        self.assertEqual(rules["columns"]["pass_rate"], "通过率")
        self.assertEqual(rules["tiers"]["new"]["unlock_min_judged"], 10)
        self.assertEqual(rules["tiers"]["new"]["unlock_min_pass_percent"], 80)
        self.assertEqual(rules["tiers"]["new"]["first_review_steps"], 4)
        self.assertEqual(rules["tiers"]["new"]["allowance_steps_cents"][-1], 20000)
        self.assertEqual(rules["tiers"]["S"]["min_pass_percent"], 95)
        self.assertEqual(rules["tiers"]["S"]["review_step_cents"], 60000)
        self.assertEqual(rules["tiers"]["S"]["limit"], 32)
        self.assertEqual((rules["tiers"]["A"]["min_pass_percent"], rules["tiers"]["A"]["high_limit"]), (90, 32))
        self.assertEqual(rules["tiers"]["B"]["first_allowance_cents"], 60000)
        self.assertEqual(rules["tiers"]["B"]["concurrency_levels"][0]["limit"], 8)
        self.assertEqual(rules["tiers"]["C"]["usual_concurrency"], 1)
        self.assertEqual(rules["notes"]["pre_review_percent"], 80)
        self.assertEqual(rules["notes"]["buffer_max_cents"], 8000)
        self.assertEqual(rules["notes"]["input_tokens_limit"], 250000)
        self.assertEqual(rules["notes"]["shared_egress_concurrency"], 128)
        self.assertEqual(rules["handoff"]["calls_limit"], 100)
        self.assertEqual(rules["handoff"]["warn_percent"], 75)

    def test_fingerprint_is_stable_and_changes_with_meaning(self):
        rules = public_rules.parse_rules(RULES_HTML)
        assert rules is not None
        first = public_rules.fingerprint(rules)
        second = public_rules.fingerprint(public_rules.parse_rules(RULES_HTML))
        self.assertEqual(first, second)
        self.assertEqual(len(first), 32)
        self.assertEqual(first, "813f339fafe5da7b60940a3094e1b6d3")
        self.assertEqual(public_rules.compare(rules, rules), [])
        self.assertIsNone(public_rules.change_event(rules, rules))

    def test_column_permutation_is_not_a_change(self):
        before = public_rules.parse_rules(RULES_HTML)
        after = public_rules.parse_rules(_permute_columns(RULES_HTML))
        self.assertIsNotNone(before)
        self.assertIsNotNone(after)
        assert before is not None and after is not None
        self.assertEqual(before, after)
        self.assertEqual(public_rules.compare(before, after), [])

    def test_unrelated_copy_and_closed_help_are_ignored(self):
        changed = RULES_HTML.replace(
            '<section class="panel" id="quality-tiers"',
            '<section class="panel fresh-class" data-random="123" id="quality-tiers"',
            1,
        )
        changed = changed.replace(
            "<h2 id=\"tier-title\">",
            '<details><summary>帮助</summary><p>通过率 1%，并发上限 999，达到上限的 99%</p></details>'
            '<p style="color:red">欢迎访问</p><h2 id="tier-title">',
            1,
        )
        before = public_rules.parse_rules(RULES_HTML)
        after = public_rules.parse_rules(changed)
        assert before is not None and after is not None
        self.assertEqual(before, after)

    def test_threshold_change_is_a_semantic_event(self):
        before = public_rules.parse_rules(RULES_HTML)
        changed = RULES_HTML.replace("≥95%</td>", "≥94%</td>", 1)
        after = public_rules.parse_rules(changed)
        assert before is not None and after is not None
        changes = public_rules.compare(before, after)
        self.assertTrue(any(c["path"] == "tiers.S.min_pass_percent" for c in changes), changes)
        event = public_rules.change_event(before, after)
        assert event is not None
        self.assertEqual(event["type"], "public_rules_changed")
        self.assertEqual(event["fingerprint_before"], public_rules.fingerprint(before))
        self.assertEqual(event["fingerprint_after"], public_rules.fingerprint(after))

    def test_header_meaning_change_is_a_header_event(self):
        before = public_rules.parse_rules(RULES_HTML)
        changed = RULES_HTML.replace('<th scope="col">通过率</th>', '<th scope="col">通过率（成功）</th>', 1)
        after = public_rules.parse_rules(changed)
        assert before is not None and after is not None
        changes = public_rules.compare(before, after)
        self.assertTrue(any(c["kind"] == "header" for c in changes), changes)
        self.assertIn("columns.pass_rate", {c["path"] for c in changes})

    def test_missing_duplicate_or_conflicting_layout_is_unknown(self):
        self.assertIsNone(public_rules.parse_rules("<html><body>no tiers here</body></html>"))
        self.assertIsNone(public_rules.parse_rules(RULES_HTML + RULES_HTML))
        self.assertIsNone(public_rules.parse_rules(RULES_HTML.replace("≥95%</td>", "<td></td>", 1)))
        # A second copy of the table is ambiguous even inside one section.
        block = re.search(r'<table.*?</table>', RULES_HTML, re.S).group(0)
        self.assertIsNone(public_rules.parse_rules(RULES_HTML.replace(block,block+block)))

    def test_conflicting_summary_note_is_rejected(self):
        broken = RULES_HTML.replace("S 并发 32，每 $600 复核", "S 并发 16，每 $600 复核", 1)
        self.assertIsNone(public_rules.parse_rules(broken))

    def test_template_numbers(self):
        template = public_rules.parse_template(TEMPLATE_TXT)
        self.assertEqual(template, {
            "rule_count": 6, "min_user_turns": 2, "min_assistant_turns": 15,
            "handoff_sections": 5, "warn_percent": 75, "handoff_filename": "HANDOFF.md",
        })
        self.assertIsNone(public_rules.parse_template("nothing"))


if __name__ == "__main__":
    unittest.main()
