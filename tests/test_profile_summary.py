"""Exercise the standalone account reader offline without opening a browser."""
from pathlib import Path
import subprocess
import unittest

from relay import judgment

READER = Path(__file__).resolve().parents[1] / 'deploy' / 'pirten-browser-status'
HEADER = ('我的质量与判卷明细 质量概览 100.0% 个人通过率 11 / 11 合格 / 已判会话 '
          '0 未通过会话 1 进行中会话 8 / 32 并发上限 升档规则：')
HOLD = '按目前表现维持 8 并发，达到下一档条件后自动调整。'
REVIEW = '再完成 4 条计入通过率的会话后评估升档，达标线为 80%。'
TAIL = ' 并发梯度与短会话豁免：若干规则'


EN_HEADER = ('My quality report and session reviews Quality overview 100.0% My pass rate '
             '11 / 11 Passed / reviewed sessions 0 Failed sessions 1 Sessions in progress '
             '8 / 32 Concurrency limit Upgrades: ')
EN_HOLD = 'Your concurrency limit stays at 8 until you qualify for the next tier.'
EN_TAIL = ' Concurrency tiers and short-session exemptions: concurrency adjusts in real time.'
EN_ITEM = ('Passed User turns: 4 · Assistant turns: 42 Please review Recorded 2024-01-15 21:00 '
           'Reviewed 2024-01-15 21:01 Cooling-off period ends 2024-01-16 21:00')
EN_LIST = 'Last 20 session reviews '


class ProfileSummary(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.script = READER.read_text()
        body = cls.script.split('# BEGIN visible verdict parser', 1)[1].split('\n', 1)[1]
        ns = {}
        exec('import datetime, re\n' + body.split('# END visible verdict parser', 1)[0], ns)
        cls.parse = staticmethod(ns['overview'])
        cls.rows = staticmethod(ns['verdicts'])

    def test_dedicated_browser_only(self):
        inner = self.script.split("<<'END_OF_VIEW'\n", 1)[1].split('\nEND_OF_VIEW', 1)[0]
        subprocess.run(['bash', '-n'], input=inner, text=True, check=True)
        compile(inner.split("python3 - <<'PY'\n", 1)[1].split('\nPY\n', 1)[0], str(READER), 'exec')
        command = inner.split('dbus-run-session -- google-chrome ', 1)[1].split(' >/dev/null', 1)[0]
        self.assertNotIn('--proxy-server', command)
        self.assertIn('--accept-lang=zh-CN,zh ', command)
        self.assertIn('https://free.pirten.com/profile', command)
        self.assertNotIn('ignore-certificate-errors', command)

    def run_reader(self,title,data):
        # Exercise the actual timed loop including its title gate, without
        # starting Chrome or accessing the host's account.
        import datetime,json,re
        from types import SimpleNamespace
        from unittest.mock import Mock
        core=self.script.split("python3 - <<'PY'\n",1)[1].split('\nPY\n',1)[0]
        body=core.split('root=tkinter.Tk()')[0].replace('import datetime, json, re, subprocess, time, tkinter','')
        loop=core[core.index('deadline=time.monotonic()'):]
        clock=iter(range(50))
        output=[]
        ns=dict(x=lambda *a:title,locate=Mock(return_value=True),page=lambda:data,json=json,datetime=datetime,re=re,
                time=SimpleNamespace(monotonic=lambda:next(clock),sleep=lambda s:None),
                print=lambda *a:output.append(' '.join(map(str,a))))
        try:
            exec(body+loop,ns)
        except SystemExit as exc:
            self.assertIn(exc.code,(2,3))
        return output[-1],ns['locate']

    def test_english_profile_title_reaches_menu_and_unknown_page_cannot(self):
        import json
        for title in ('Profile Settings - Pirten - Google Chrome','个人设置 - Pirten - Google Chrome'):
            with self.subTest(title=title):
                out,locate=self.run_reader(title,HEADER+HOLD+TAIL)
                locate.assert_called_once_with('Pass Rate & Reasons' if 'Profile Settings' in title else '通过率与原因')
                self.assertEqual(json.loads(out)['limit'],8)
        out,locate=self.run_reader('Other - Pirten - Google Chrome',HEADER+HOLD+TAIL)
        self.assertIn('PAGE_NOT_VERIFIED',out)
        locate.assert_not_called()

    def test_english_overview_and_verdict_reach_browser_output(self):
        import json
        expected=self.parse(HEADER+HOLD+TAIL)
        doc=(EN_HEADER+EN_HOLD+EN_TAIL+' Session actions On this page: 1 '+EN_ITEM+' '+
             EN_LIST+'Turn counts include client context messages and tool calls. '+EN_ITEM)
        self.assertEqual(self.parse(doc),expected)
        output,locate=self.run_reader('Profile Settings - Pirten - Google Chrome',doc)
        locate.assert_called_once_with('Pass Rate & Reasons')
        payload=json.loads(output)
        self.assertEqual({k:payload[k] for k in expected},expected)
        rows=payload['judgment_rows']
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0],dict(state='passed',user_turns=4,assistant_turns=42,phase='check',
                                      recorded_at=1705323600,settled_at=1705323660,reason=''))
        self.assertEqual(rows,judgment.normalize(rows,rows[0]['settled_at']))

    def test_pass_rate_cap_is_not_granted_capacity(self):
        import json
        title = 'Profile Settings - Pirten - Google Chrome'
        text = (EN_HEADER.replace('100.0%', '91.7%').replace('11 / 11','11 / 12')
                .replace('0 Failed','1 Failed') +
                'Your overall pass rate is below 95%, so concurrency is capped at 32' + EN_TAIL)
        result, _ = self.run_reader(title, text)
        self.assertNotIn('PAGE_NOT_VERIFIED', result)
        row = json.loads(result)
        self.assertEqual((row['limit'], row['max_limit'], row['in_progress']), (8, 32, 1))
        self.assertEqual((row['next_review'],row['threshold_percent']), (None,None))
        for bad in ('below 120%', 'below 85%', 'below 95%%', 'below 95% suspended'):
            self.assertIsNone(self.parse(text.replace('below 95%',bad)))
        for bad in ('at 0','at 4','at 33','at 32 until tomorrow'):
            self.assertIsNone(self.parse(text.replace('at 32',bad)))
        self.assertIsNone(self.parse(text.replace('91.7%', 'Calculating')))

    def test_chinese_tier_ceiling_never_overrides_grant(self):
        text = (HEADER.replace('100.0%', '91.7%').replace('11 / 11','11 / 12')
                .replace('0 未通过','1 未通过') + '累计通过率低于 95%，并发上限为 32。' + TAIL)
        self.assertEqual(self.parse(text)['limit'], 8)
        self.assertIsNone(self.parse(text.replace('为 32','为 4')))
        self.assertIsNone(self.parse(text.replace('为 32','为 32，已暂停')))

    def test_english_review_threshold_is_independent_of_capacity(self):
        countdown='Complete 4 more qualifying sessions for your next evaluation at a pass rate of 80%.'
        sample=EN_HEADER.replace('100.0%','Calculating')+countdown+EN_TAIL
        row=self.parse(sample)
        self.assertEqual((row['limit'],row['next_review'],row['threshold_percent']),(8,4,80.0))
        self.assertIsNone(row['pass_rate'])
        for bad in (sample.replace('80%','110%'),sample.replace('80%','80'),
                    sample.replace('4 more','many more')):
            self.assertIsNone(self.parse(bad))

    def test_english_does_not_authorize_mixed_or_damaged_counters(self):
        good=EN_HEADER+EN_HOLD+EN_TAIL
        for txt in (good+good, good+HEADER+HOLD+TAIL, good.replace('stays at 8','stays at 4'),
                    good.replace('1 Sessions','Sessions'),good.replace('11 / 11','12 / 11'),
                    good.replace('8 / 32','9 / 8'),good.replace('100.0%','101%'),
                    EN_HEADER+EN_TAIL,EN_HEADER+EN_HOLD,good.replace('My quality report','Login')):
            with self.subTest(txt=txt):
                self.assertIsNone(self.parse(txt))

    def test_english_verdict_phases_collisions_and_unknowns(self):
        for label,code in (('Confirmation needed','confirmation'),('Cooling-off period','cooling'),
                           ('Please review','check'),('Delivered','delivered'),('Confirmed','confirmed')):
            rec=EN_ITEM.replace('Please review',label)
            rows=self.rows('Session actions '+rec+' '+EN_LIST+rec+' '+rec)
            self.assertEqual(len(rows),2)
            self.assertEqual(rows[0]['phase'],code)
        for label,code in (('Failed','failed'),('Not counted','excluded'),('Pending review','pending')):
            row=EN_ITEM.split(' Reviewed ')[0].replace('Passed',label)
            rows=self.rows(EN_LIST+row+' Unrelated private text')
            self.assertEqual(rows[0]['state'],code)
            self.assertNotIn('private',repr(rows))
        for row in (EN_ITEM.replace('Passed','Unknown'), EN_ITEM.replace('Passed','Not Passed'),
                    EN_ITEM.replace('Assistant turns','Assistant count'), EN_ITEM+EN_LIST):
            self.assertIsNone(self.rows(EN_LIST+row))

    def test_current_tier_has_no_countdown_or_threshold(self):
        self.assertEqual(self.parse(HEADER + HOLD + TAIL), dict(
            pass_rate='100.0%', passed=11, judged=11, failed=0, in_progress=1,
            limit=8, max_limit=32, next_review=None, threshold_percent=None))

    def test_original_countdown(self):
        row = self.parse(HEADER.replace('100.0%', '统计中').replace('规则：', '规则 ') + REVIEW + TAIL)
        self.assertIsNone(row['pass_rate'])
        self.assertEqual((row['next_review'], row['threshold_percent']), (4, 80.0))

    def test_invalid_or_ambiguous_summary_is_not_authority(self):
        good = HEADER + HOLD + TAIL
        for value in (good + good, HEADER + HOLD, HEADER + TAIL, HEADER + REVIEW + HOLD + TAIL,
                      good.replace('维持 8', '维持 16'), good.replace('8 / 32', '8 / 4'),
                      good.replace('11 / 11', '12 / 11'), good.replace('100.0%', '100.1%'),
                      good.replace('个人通过率', ''), good.replace('我的质量与判卷明细', '登录'),
                      HEADER + REVIEW.replace('80%', '180%') + TAIL,
                      HEADER + REVIEW.replace('80%', '') + TAIL):
            with self.subTest(value=value):
                self.assertIsNone(self.parse(value))

    def test_inspection_label_is_separate_from_verdict(self):
        record = '合格 用户 5 轮 · 助手 20 轮 请检查 录制 2026-01-01 14:00'
        rows = self.rows('会话操作 ' + record + ' 最近 20 条判卷明细 ' + record)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['state'], rows[0]['phase']), ('passed', 'check'))
        self.assertEqual(judgment.normalize(rows, rows[0]['recorded_at']), rows)
