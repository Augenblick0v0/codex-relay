from pathlib import Path
import datetime
import re
import unittest
from relay import account


class InheritedWindow(unittest.TestCase):
    def test_preview_is_not_a_grant(self):
        text = ('My quality report and session reviews Quality overview 96.0% My pass rate · By session count '
                '24 / 25 Passed / reviewed sessions 1 Failed sessions 0 Sessions in progress 8 / 32 Concurrency limit '
                'The 24-hour Gemini grace period is active. No tier reductions, throttling or suspensions under these changes. '
                'Your cumulative pass rate divides passes by eligible reviewed sessions. The preview does not change your limits. '
                'Rolling pass rate ' + 'example ' * 160 + 'preview only · 88% Concurrency comparison · sessions → spend preview 8 → 16 '
                'First review pending · In effect Pass rate, last 50 sessions 96.0% (24/25) · '
                'Concurrency limit 8 · Previous limits retained until initial placement · $500.00 ')
        self.assertEqual(self.ns['overview'](text)['limit'], 8)
        for before, after in [('limit 8','limit 16'), ('example ','suspended '), ('In effect','paused'),
                              ('By session count','By spend'), ('preview only','unknown')]:
            self.assertIsNone(self.ns['overview'](text.replace(before,after)))

    @classmethod
    def setUpClass(cls):
        reader = (Path(__file__).resolve().parents[1]/'deploy/pirten-browser-status').read_text()
        code = reader.split('# BEGIN visible verdict parser', 1)[1].split('\n', 1)[1].split('# END visible verdict parser')[0]
        cls.ns = dict(datetime=datetime, re=re)
        exec(code, cls.ns)

    def test_independent_grants_and_lifetime_bound(self):
        card = ('First review pending · In effect Pass rate, last 50 sessions 96.0% (24/25) · '
                'Concurrency limit 8 · Previous limits retained until initial placement · $500.00 ')
        heading = ('My quality report and session reviews Quality overview 96.0% My pass rate '
                   '24 / 25 Passed / reviewed sessions 1 Failed sessions 0 Sessions in progress '
                   '8 / 32 Concurrency limit Your cumulative pass rate includes reviewed sessions. ')
        snap = self.ns['overview'](heading+card)
        self.assertEqual(snap['limit'], 8)
        self.assertIsNone(snap['current_period_balance_cents'])
        for broken in (card+card, card.replace('limit 8','limit 9'),card.replace('In effect','Expired')):
            self.assertIsNone(self.ns['overview'](heading+broken))
        dash = ('Dashboard 96.0% My pass rate '+card+
                'Today Cost $1.0000 Standard: $1.0000 Total: $23.4567 / $27.8901 Today Tokens 100')
        update = self.ns['inherited_usage'](dash,snap)
        self.assertEqual(update['current_period_balance_cents'],47210)
        full = dict(snap, **update, observed_at='2027-01-01T10:00:00+08:00')
        self.assertEqual(account.normalize_snapshot(full)['lifetime_cost_micros'],27890100)
        self.assertIsNone(account.normalize_snapshot(dict(full,current_period_balance_cents=47211)))
        for broken in (dash+dash,dash.replace('Total:', 'Last day:'),dash.replace('$500.', '$400.')):
            self.assertIsNone(self.ns['inherited_usage'](broken,snap))
