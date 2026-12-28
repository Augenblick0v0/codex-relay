from unittest.mock import patch
from relay import container, guard, gateway, updater, webextras, route
from tests.test_core import Fixture

class Safeguards(Fixture):
    def test_dispatch_switch_and_holds(self):
        self.assertTrue(guard.dispatch_enabled(self.cfg))
        self.assertFalse(guard.dispatch_enabled(dict(self.cfg,enabled=False)))
        with patch.object(guard.release,'ReleaseStore') as versions:
            versions.return_value.current.return_value=dict(source='official-sigstore',version='v')
            versions.return_value.summary.return_value=dict(paused=[])
            self.assertTrue(guard.ready(self.db,self.cfg))
            self.db.meta('hold:'+self.cfg['api_base_url'],dict(code='rate_limited'))
            self.assertFalse(guard.ready(self.db,self.cfg))

    def test_pinned_mounts(self):
        pin=dict(runtime_image='pinned',codex_dir='/verified/pkg',bridge_path='/verified/bridge',
                 codex_version='0.180.0',vision_path='/verified/helper')
        cfg=dict(self.cfg,pin=pin)
        work=self.root/'work'
        cmd=container.flags(('run','A'),work,'pinned',self.root/'gate',cfg)
        self.assertIn('RELAY_VISION_MCP=1',cmd)
        self.assertIn('RELAY_CODEX_VERSION=0.180.0',cmd)
        self.assertNotIn('/root/',str(cmd))
        self.assertIn('dst=/opt/codex,readonly',str(cmd))
        verify=container.flags(('run','A'),work,'pinned',cfg=cfg)
        self.assertNotIn('gate',str(verify))
        self.assertNotIn('vision',str(verify))
        with self.assertRaises(ValueError):
            container.flags(('run','A'),work,'changed',self.root/'gate',cfg)

    def test_budget(self):
        self.submit()
        key=self.db.claim()
        meta=dict(model='x',max_output=100,estimated_input=10)
        opts=dict(task_cost_limit_micros=220,price_input=2,price_output=2)
        guard.budget(self.db,key,meta,opts)
        self.assertEqual(meta['task_reserved_micros'],220)
        for bad in [dict(opts,task_cost_limit_micros=219),dict(opts,price_input=0)]:
            with self.assertRaises(ValueError):
                guard.budget(self.db,key,meta,bad)

    def test_artifact_replaced(self):
        f=self.db.root/'test.patch'
        f.write_text('verified')
        guard.seal(self.db,f)
        guard.check(self.db,f)
        f.write_text('changed')
        with self.assertRaises(ValueError):
            guard.check(self.db,f)

    def test_embedded_images_and_private_markers(self):
        for text in ('data:image/png;base64,abc','company confidential','内部机密：样例'):
            with self.assertRaises(gateway.Blocked):
                gateway.check_text(text)

    def test_disabled_timer_and_dedup(self):
        from uuid import uuid4
        conf=self.root/'conf'
        conf.mkdir()
        with patch.object(updater,'fetch',return_value=b'{}') as read:
            updater.tick(self.root,conf)
            read.assert_not_called()
            view=webextras.read_updates(conf)
            webextras.request_update_action(conf,'check',str(uuid4()),view['version'])
            updater.tick(self.root,conf)
            updater.tick(self.root,conf)
            self.assertEqual(read.call_count,1)
            self.assertEqual(webextras.updates_view(self.root,conf)['actions'][0]['status'],'failed')
