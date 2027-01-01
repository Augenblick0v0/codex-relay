"""The reasoning_incomplete verdict reason: whitelist, bilingual readers and
backfilling a failed record whose reason was missing when it was first seen."""
import json
import unittest
from pathlib import Path

from datetime import datetime
from unittest.mock import patch
from relay import account, account_sync, judgment, notices
from relay.account import read_status
from tests.test_account import completed
from tests.test_judgment import JudgmentFixture, STAMP, sample

ZH = '思考设置或回复信息不完整'
EN_TITLES = (
    'Incomplete reasoning settings or response information',
    'Incomplete reasoning settings or response',
    'Incomplete reasoning data or response',
)


def parse(text):
    path = Path(__file__).resolve().parents[1] / 'deploy' / 'pirten-browser-status'
    body = path.read_text().split('# BEGIN visible verdict parser', 1)[1].split('\n', 1)[1]
    code = body.split('# END visible verdict parser', 1)[0]
    ns = {}
    exec('import datetime, re\n' + code, ns)
    return ns['verdicts'](text)


CN_ROW = '未通过 用户 3 轮 · 助手 79 轮 冷静期内 录制 2026-01-01 12:30 结算 2026-01-01 12:31 '
EN_ROW = 'Failed User turns: 3 · Assistant turns: 79 Recorded 2026-01-01 12:30 '


class ReasonWhitelist(unittest.TestCase):
    def test_step_recorded_and_unrelated_titles(self):
        text = CN_ROW.replace(' 录制 ', ' 本步录制 ')
        self.assertEqual(parse('最近 20 条判卷明细 ' + text + ZH)[0]['reason'], 'reasoning_incomplete')
        self.assertEqual(parse('Last 20 session reviews ' + EN_ROW + 'Incomplete reasoning data')[0]['reason'], '')

    def test_exact_display_text_and_normalize_accepts_it(self):
        self.assertEqual(judgment.REASONS['reasoning_incomplete'], ZH)
        for state in ('failed', 'excluded'):
            row = dict(sample(state, reason='reasoning_incomplete'), phase='', settled_at=None)
            clean = judgment.normalize([row], STAMP + 120)
            self.assertIsNotNone(clean)
            self.assertEqual(clean[0]['reason'], 'reasoning_incomplete')
        for state in ('passed', 'pending'):
            self.assertIsNone(judgment.normalize(
                [dict(sample(state, reason='reasoning_incomplete'), phase='', settled_at=None)],
                STAMP + 120))


class ReasonReader(unittest.TestCase):
    def test_chinese_reader_accepts_the_chinese_title(self):
        rows = parse('会话操作 ' + CN_ROW + ZH + ' 最近 20 条判卷明细')
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['state'], rows[0]['reason']), ('failed', 'reasoning_incomplete'))
        self.assertEqual(rows, judgment.normalize(rows, STAMP + 120))

    def test_english_reader_accepts_each_known_english_title(self):
        for title in EN_TITLES:
            with self.subTest(title=title):
                rows = parse('Last 20 session reviews ' + EN_ROW + title)
                self.assertEqual((rows[0]['state'], rows[0]['reason']),
                                 ('failed', 'reasoning_incomplete'))

    def test_both_readers_accept_the_other_languages_title(self):
        cn = parse('会话操作 ' + CN_ROW + EN_TITLES[0] + ' 最近 20 条判卷明细')
        self.assertEqual(cn[0]['reason'], 'reasoning_incomplete')
        en = parse('Last 20 session reviews ' + EN_ROW + ZH)
        self.assertEqual(en[0]['reason'], 'reasoning_incomplete')

    def test_unknown_reason_and_page_body_are_never_echoed(self):
        rows = parse('会话操作 ' + CN_ROW + '网页正文 SECRET_BODY 最近 20 条判卷明细')
        self.assertEqual(rows[0]['reason'], '')
        self.assertNotIn('SECRET_BODY', json.dumps(rows, ensure_ascii=False))
        en = parse('Last 20 session reviews ' + EN_ROW + 'PRIVATE REASON TEXT')
        self.assertEqual(en[0]['reason'], '')
        self.assertNotIn('PRIVATE', json.dumps(en, ensure_ascii=False))

    def test_reason_is_not_attached_to_a_passed_row(self):
        text = '会话操作 ' + CN_ROW.replace('未通过', '合格') + ZH + ' 最近 20 条判卷明细'
        self.assertEqual(parse(text)[0]['reason'], '')


class ReasonBackfill(JudgmentFixture):
    def test_verified_detail_only_cannot_supply_dispatch_capacity(self):
        sid = self.seed()
        payload = dict(detail_only=True, limit=32, email='PRIVATE',
                       observed_at=datetime.fromtimestamp(self.now+300,account.SHANGHAI_TZ).isoformat(),
                       judgment_rows=[sample('failed', reason='reasoning_incomplete')])
        with patch.object(account.subprocess,'run',return_value=completed(json.dumps(payload))):
            result = read_status()
        self.assertFalse(result['ok'])
        self.assertNotIn('PRIVATE', repr(result))
        self.assertNotIn('limit', result)
        self.reader.side_effect = lambda: result
        self.tick(300)
        self.assertTrue(self.view()['judgment_fresh'])
        self.assertFalse(self.view()['summary_fresh'])
        self.assertIsNone(account_sync.dispatch_snapshot(self.db, 3600))
        self.assertEqual(self.grade(sid)['reason'], ZH)

    def test_notice_once_and_missing_title_does_not_erase_reason(self):
        sid = self.seed()
        self.db.meta('notices:account_sync',dict(state='failed', judgment_error='failed'))
        self.rows = [sample('failed', reason='reasoning_incomplete')]
        self.tick(300)
        notices.sync_account(self.db)
        self.tick(60, manual=True)
        self.rows = [sample('failed', reason='')]
        self.tick(60, manual=True)
        self.assertEqual(self.grade(sid)['reason'], ZH)
        self.assertEqual(len(self.db.ledger.judgments()), 1)
        with self.db.tx() as sql:
            rows = sql.execute("SELECT count,summary FROM relay_notices WHERE session_id=? AND state='open' AND code='reasoning_incomplete'", (sid,))
            self.assertEqual([(r[0], ZH in r[1]) for r in rows], [(1, True)])

    def test_failed_empty_reason_backfills_on_a_later_verified_sample(self):
        sid = self.seed()
        self.rows = [sample('failed', reason='')]
        self.tick(300)
        self.assertEqual((self.grade(sid)['state'], self.grade(sid)['reason']), ('failed', ''))
        first = [dict(row) for row in self.db.ledger.judgments()]
        self.assertEqual([(r['version'], r['result'], r['reason']) for r in first],
                         [(1, 'failed', '')])
        self.assertEqual(self.view()['judgment_pending'], 0)
        self.assertIsNone(self.view()['judgment_next_at'])

        self.rows = [sample('failed', reason='reasoning_incomplete')]
        self.tick(60, manual=True)
        self.assertEqual(self.grade(sid)['state'], 'failed')
        self.assertEqual(self.grade(sid)['reason'], ZH)
        rows = self.db.ledger.judgments()
        self.assertEqual([(r['version'], r['result'], r['reason']) for r in rows],
                         [(1, 'failed', ''), (2, 'failed', ZH)])
        self.assertEqual([dict(r) for r in rows][0], first[0])
        calls = self.reader.call_count
        self.assertEqual(self.view()['judgment_pending'], 0)
        self.assertIsNone(self.view()['judgment_next_at'])
        self.tick(60)
        self.assertEqual(self.reader.call_count, calls)
        self.assertEqual(len(self.db.ledger.judgments()), 2)

    def test_backfill_arrives_on_an_ordinary_auto_sample(self):
        sid = self.seed()
        self.view('settings', auto_minutes=1, version=0, judgment_minutes=5)
        self.rows = [sample('failed', reason='')]
        self.tick(300)
        self.assertEqual(self.grade(sid)['reason'], '')
        self.rows = [sample('failed', reason='reasoning_incomplete')]
        self.tick(60)
        self.assertEqual(self.grade(sid)['reason'], ZH)
        self.assertEqual(len(self.db.ledger.judgments()), 2)
        self.tick(60)
        self.assertEqual(len(self.db.ledger.judgments()), 2)

    def test_a_different_or_colliding_record_cannot_attach_the_reason(self):
        sid = self.seed()
        self.rows = [sample('failed', reason='')]
        self.tick(300)
        self.rows = [sample('failed', turns=78, reason='reasoning_incomplete')]
        self.tick(60, manual=True)
        self.assertEqual(self.grade(sid)['reason'], '')
        self.assertEqual(len(self.db.ledger.judgments()), 1)
        self.rows = [sample('failed', reason='reasoning_incomplete')] * 2
        self.tick(60, manual=True)
        self.assertEqual(self.grade(sid)['state'], 'failed')
        self.assertEqual(self.grade(sid)['reason'], '')
        self.assertEqual(len(self.db.ledger.judgments()), 1)


if __name__ == '__main__':
    unittest.main()
