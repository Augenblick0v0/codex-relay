from pathlib import Path
import tempfile
import unittest
from relay import notices,rule_watch
from relay.store import Store


class RuleWatch(unittest.TestCase):
    def test_drift_and_recovery(self):
        root=Path(__file__).parent/'fixtures'
        page=(root/'pirten_public_rules_zh.html').read_text()
        guide=(root/'pirten_public_template_zh.txt').read_text()
        with tempfile.TemporaryDirectory() as tmp:
            db=Store(Path(tmp))
            def read(text):
                return rule_watch.refresh(db, lambda path: guide if 'AGENTS' in path else text)
            self.assertEqual(read(page)['state'],'verified')
            changed=page.replace('≥95%</td>', '≥96%</td>')
            for _ in range(2):
                self.assertEqual(read(changed)['state'],'changed')
            self.assertEqual(notices.count_pending(db),1)
            self.assertEqual(read(page)['state'],'verified')
            self.assertEqual(notices.count_pending(db),2)
            self.assertEqual(read(page.replace('跨日累计','按日使用'))['state'],'changed')
            self.assertEqual(read(page.replace('跨日累计','跨日累计 2027-02-01'))['state'],'changed')
            self.assertEqual(read('UNKNOWN_BODY')['state'],'unknown_layout')
            self.assertNotIn('UNKNOWN_BODY',str(notices.list_notices(db)))
            self.assertIsNone(db.meta('account'))
