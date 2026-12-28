"""No browser login, upstream, Codex executable or Docker daemon required."""
import base64
from io import BytesIO
import json
from pathlib import Path
import shutil
import time
from unittest.mock import patch
from PIL import Image
from relay import dashboard, engine, guard, media, route, vision, vision_config, web, webextras
from tests.test_core import Fixture,seed
from tests.test_vision_config import make_profile


class AdminFlows(Fixture):
    def setUp(self):
        super().setUp()
        self.conf=self.root/'conf'
        self.conf.mkdir()
        shutil.copy('deploy/relay.toml',self.conf/'relay.toml')
        for mod,key,val in [(web,'CONF',self.conf),(web,'ROOT',self.db.root),(route,'CONF',self.conf)]:
            obj=patch.object(mod,key,val)
            obj.start()
            self.addCleanup(obj.stop)
        self.args=dict(self.spec(),plan_id='p',plan_version='v1',source='plan')
        self.values=dict(enabled=True,default_profile='p1',
            profiles=[make_profile(webextras.vision_view(self.conf)['defaults'])])
        self.view=vision_config.save_config(self.conf,self.values,
                                            api_key='fixture-only-key',api_key_profile='p1')

    def new_request(self):
        return route.prepare(self.db,dict(self.args,vision=True),self.cfg,lambda _:None,seed)

    def test_attachments_bound_to_visible_consent(self):
        consent=self.new_request()['consent_id']
        buf=BytesIO()
        Image.new('RGB',(180,80),'white').save(buf,format='JPEG')
        payload=dict(consent=consent,task='A',image=base64.b64encode(buf.getvalue()).decode())
        with patch.object(vision.VisionService,'_ask',side_effect=AssertionError) as ask:
            with self.assertRaises(ValueError):
                web.operation(dict(op='vision_attachment',payload=dict(payload,task='B')))
            item=web.operation(dict(op='vision_attachment',payload=payload))
            self.assertEqual(set(item),{'id','bytes'})
            c=web.operation(dict(op='dash_consents'))['items'][0]
            self.assertEqual(c['attachments'],{'A':[item['id']]})
            approval=dict(op='dash_consent_approve',consent_id=consent,confirm_vision=True)
            with self.assertRaisesRegex(ValueError,'清单'):
                web.operation(approval)
            web.operation(dict(approval,attachments=c['attachments']))
            with self.assertRaises(ValueError):
                web.operation(dict(op='vision_attachment',payload=payload))
            dashboard.revoke_consent(self.db.root,consent)
            media.expire(self.db,self.conf)
            self.assertFalse(media.images(self.db.root,consent,'A'))
            ask.assert_not_called()

    def test_synthetic_requires_confirmation_and_has_separate_accounting(self):
        version=self.view['version']
        self.assertEqual(web.operation(dict(op='vision_test')),{'test':{}})
        with self.assertRaises(ValueError):
            media.synthetic(self.db.root,self.conf,dict(version=version))
        with patch.object(vision.VisionService,'_ask',return_value=('蓝色方块',dict(input_tokens=100,output_tokens=5,total_tokens=105))) as ask:
            request=dict(op='vision_test',payload=dict(version=version,confirm=True))
            self.assertEqual(web.operation(request)['test']['state'],'queued')
            ask.assert_not_called()
            with self.assertRaises(ValueError):
                web.operation(request)
            media.process(self.db,self.conf)
            media.process(self.db,self.conf)
            response=web.operation(dict(op='vision_test'))['test']
            self.assertEqual(response['state'],'completed',response)
            ask.assert_called_once()
            self.assertFalse((self.db.root/'vision/vision.sqlite3').exists())

    def test_untracked_approval_is_distinct(self):
        facts=dict(git=True,dirty=[],untracked=['unrelated','a.py'],head='0')
        with patch.object(route.workspace,'repo_facts',return_value=facts):
            with self.assertRaisesRegex(ValueError,'untracked'):
                route.prepare(self.db,self.args,self.cfg,lambda _:None,seed)
            req=route.prepare(self.db,dict(self.args,confirm_untracked=True),self.cfg,lambda _:None,seed)
        self.assertEqual(req['baseline']['untracked'],['a.py'])
        with self.assertRaisesRegex(ValueError,'未跟踪'):
            dashboard.approve_consent(self.db.root,req['consent_id'])
        dashboard.approve_consent(self.db.root,req['consent_id'],confirm_untracked=True)

    def test_pin_cost_unknown_and_blocked(self):
        for val in (0,157,None):
            row=dict(input_tokens=100,output_tokens=5,meta=json.dumps(dict(estimated_micros=val)))
            summary=dashboard._cost_summary([row],[],{'input_per_mtok':12})
            self.assertEqual(summary['unknown_count'],int(val is None))
            self.assertEqual(summary['estimated_micros'],val or 0)
        self.assertTrue(dashboard.read_policy(self.conf)['auto_review'])
        self.assertNotIn('REPORT',engine.initial_prompt({},False,False))

    def test_hold_recheck(self):
        key='hold:'+self.cfg['api_base_url']
        self.db.meta(key,dict(error_id='a',review_after=int(time.time())+120))
        self.assertFalse(guard.ready(self.db,self.cfg))
        with self.assertRaises(ValueError):
            dashboard.resume(self.db.root,self.conf,'a')
        self.db.meta(key,dict(error_id='b',review_after=0))
        with self.assertRaises(ValueError):
            dashboard.resume(self.db.root,self.conf,'a')
        self.assertTrue(dashboard.resume(self.db.root,self.conf,'b')['ok'])
        self.assertIsNone(self.db.meta(key))

    def test_manual_sensitive_text_and_missing_key(self):
        with self.assertRaises(ValueError):
            dashboard.save_statement(self.db.root,self.conf,dict(
                observed_at='2026-12-26T15:00:00+08:00',account_id='company confidential'))
        self.assertFalse((self.conf/'quota-statement.json').exists())
        with self.assertRaises(ValueError):
            vision_config.save_config(self.root/'empty',self.values)

    def test_trial_daily_and_incomplete_quality(self):
        from relay import quota
        day=quota.beijing_date()
        trial=dict(observed_at=day+'T08:00:00+08:00',counts=dict(judged=5,passed=5),
                   amounts=dict(gross_micros=50000000,released_micros=20000000,held_micros=5000000))
        with patch('relay.webstate._service_state',return_value='active'):
            view=dashboard.save_statement(self.db.root,self.conf,trial)['page']['view']
            self.assertEqual(view['estimate']['available_micros'],85000000)
            daily=dict(trial,period=day,quota_type='daily',counts=dict(judged=30,passed=29),
                       quality=dict(recent_passed=19,efficiency='0.45',hard_violations=0,low_cache_loss=False),
                       amounts=dict(trial['amounts'],daily_limit_micros=3200000000))
            view=dashboard.save_statement(self.db.root,self.conf,daily)['page']['view']
            self.assertEqual(view['estimate']['available_micros'],3145000000)
            self.assertEqual(view['unlimited']['status'],'unknown')
            self.assertIsNone(view['authorized_limit'])
            with self.assertRaises(ValueError):
                dashboard.save_statement(self.db.root,self.conf,dict(daily,permission=True))

    def test_policy_conflict_and_no_implicit_apply(self):
        initial=dashboard.policy_view(self.conf)
        dashboard.save_policy(self.conf,dict(price_input='4'),initial['version'])
        with self.assertRaises(ValueError):
            dashboard.save_policy(self.conf,dict(auto_review=False),initial['version'])
        self.assertFalse(webextras.read_updates(self.conf)['settings']['auto_apply'])

    def test_official_updater_requires_compatibility(self):
        from relay import release,updater
        from tests.test_release import make_package_archive
        archive=make_package_archive(self.root/'cache','1.2.3')
        url='https://github.com/openai/codex/releases/download/rust-v1.2.3/'+release.ASSET
        candidate=release.Candidate('1.2.3','rust-v1.2.3',release.ASSET,url,
            release.sha256_file(archive),archive.stat().st_size,url+'.sigstore')
        image='sha256:'+'a'*64
        store=release.ReleaseStore(self.db.root/'releases')
        with patch.object(updater,'verify') as signature,patch.object(updater,'fetch',
                side_effect=lambda u,limit:b'synthetic' if u.endswith('sigstore') else archive.read_bytes()),                 patch.object(updater,'compatibility',side_effect=release.VerificationError) as check:
            with self.assertRaises(release.VerificationError):
                updater.apply(store,candidate,image)
            self.assertIsNone(store.current())
            check.side_effect=None
            check.return_value=dict(ok=True)
            updater.apply(store,candidate,image)
            self.assertEqual(signature.call_count,2)
            self.assertEqual(store.current()['source'],'official-sigstore')
            self.assertEqual(store.claim('test-run')['runtime_image'],image)
            self.assertTrue(store.verify_run('test-run')['ok'])
