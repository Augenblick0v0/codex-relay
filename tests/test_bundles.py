"""Offline, temporary sources only. No real account, Docker or model traffic."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import shutil
import subprocess
from unittest.mock import patch

from relay import bundles, cli, endpoint, engine, gateway, guard, route, store, workspace
from tests.test_core import Fixture, task


class Bundles(Fixture):
    def setUp(self):
        super().setUp()
        self.cfg['public_repositories'] = []
        cfg = patch.object(cli, 'config', return_value=self.cfg)
        cfg.start()
        self.addCleanup(cfg.stop)
        self.files = [dict(path='src/demo.py', text='result = 12\n'),
                      dict(path='sample.txt', text='Test input\n')]

    def stage(self, files=None):
        return cli.dispatch(self.db, 'stage', dict(public=True, files=self.files if files is None else files))

    def plan(self):
        staged = self.stage()
        return dict(public=True, repo=staged['repo'], paths=staged['paths'], tasks=[task(write='src')],
                    plan_id='demo', plan_version='1', source='plan')

    def test_empty_list_permits_only_staged_files_and_never_auto_approves(self):
        with self.assertRaisesRegex(ValueError, 'repository_not_approved'):
            store.validate(self.spec(), self.cfg, gateway.check_text, root=self.db.root)
        plan = self.plan()
        self.assertEqual(plan['paths'], ['sample.txt','src'])
        self.assertFalse((Path(plan['repo'])/'.git').exists())
        prepared = cli.dispatch(self.db, 'prepare', plan)
        self.assertEqual(prepared['status'], 'pending')
        self.assertEqual(prepared['material']['count'], 2)
        self.assertEqual(prepared['baseline']['files'], ['sample.txt', 'src/demo.py'])
        self.assertNotIn('result = 12', json.dumps(prepared))
        consent = prepared['consent_id']
        with patch.object(cli.guard, 'ready', return_value=True):
            with self.assertRaisesRegex(ValueError, 'consent_not_approved'):
                cli.dispatch(self.db, 'submit', dict(plan, consent=consent))
            route.approve(self.db, consent)
            with self.assertRaisesRegex(ValueError, 'plan_mismatch'):
                cli.dispatch(self.db, 'submit', dict(plan, consent=consent, paths=['src']))
            rid = cli.dispatch(self.db, 'submit', dict(plan, consent=consent))['run']
            with self.assertRaisesRegex(ValueError, 'consent_already_used'):
                cli.dispatch(self.db, 'submit', dict(plan, consent=consent))
        self.assertTrue(route.check_run(self.db, rid, self.cfg)['ok'])
        base = self.db.root/rid/'base'
        work = base.parent/'work'
        shutil.copytree(base,work)
        (work/'src/demo.py').write_text('result = 13\n')
        self.assertEqual((base/'src/demo.py').read_text(),'result = 12\n')
        self.assertEqual((Path(plan['repo'])/'src/demo.py').read_text(),'result = 12\n')
        artifact = base.parent/'demo.patch'
        self.assertEqual(workspace.collect(base,work,artifact,['src'],gateway.check_text),['src/demo.py'])
        route.revoke(self.db, consent)
        with self.assertRaisesRegex(ValueError, 'consent_revoked'):
            route.check_run(self.db,rid,self.cfg)

    def test_staged_task_through_isolated_runner_and_collection(self):
        plan = self.plan()
        consent = cli.dispatch(self.db, 'prepare', plan)['consent_id']
        route.approve(self.db, consent)
        rid = route.submit(self.db, dict(plan, consent=consent), self.cfg, gateway.check_text)['run']
        key = self.db.claim()

        def run(db, key, cfg, secret, work, socket, prompt):
            self.assertEqual(work, self.db.root/rid/'A/s1/work')
            self.assertEqual(sorted(p.name for p in work.iterdir()), ['sample.txt','src'])
            self.assertNotIn(plan['repo'], prompt)
            (work/'src/demo.py').write_text('result = 13\n')
            return 'done', 'updated demo'

        def verify(key, copy, command, image):
            self.assertNotEqual(copy, self.db.root/rid/'A/s1/work')
            return int((copy/'src/demo.py').read_text() != 'result = 13\n')

        state, why = engine.execute(self.db, key, self.cfg, 'fixture', run, verify)
        self.assertEqual(state, 'done')
        self.db.finish(key, state, why)
        engine.integrate(self.db, rid, self.cfg, verify)
        result = cli.dispatch(self.db, 'collect', dict(run=rid))
        self.assertEqual(result['integration']['state'], 'verified')
        self.assertEqual(result['integration']['files'], ['src/demo.py'])
        self.assertEqual((Path(plan['repo'])/'src/demo.py').read_text(), 'result = 12\n')

    def test_git_documents_cannot_form_a_consent_even_when_explicit(self):
        subprocess.run(['git','init','-q'], cwd=self.repo, check=True)
        (self.repo/'src').mkdir()
        (self.repo/'src/secret.md').write_text('internal use only')
        subprocess.run(['git','add','src'],cwd=self.repo,check=True)
        self.cfg['public_repositories'] = [str(self.repo)]
        plan = dict(self.plan(), repo=str(self.repo), paths=['src'])
        with self.assertRaisesRegex(ValueError, 'empty_material'):
            cli.dispatch(self.db, 'prepare', plan)
        plan['paths'] = ['src/secret.md']
        plan['tasks'][0]['write'] = plan['paths']
        with self.assertRaisesRegex(ValueError, 'markdown_not_allowed'):
            cli.dispatch(self.db, 'prepare', dict(plan,confirm_untracked=True))
        self.assertFalse(route.pending(self.db))

    def test_exact_selection_and_destination_recheck(self):
        plan = dict(self.plan(), paths=['src'])
        preview = cli.dispatch(self.db,'prepare',plan)
        self.assertEqual(preview['baseline']['files'], ['src/demo.py'])
        consent = preview['consent_id']
        route.approve(self.db, consent)
        with self.assertRaisesRegex(ValueError, 'destination_changed'):
            route.submit(self.db,dict(plan,consent=consent),dict(self.cfg,api_base_url=endpoint.LEGACY_BASE_URL))
        rid = route.submit(self.db,dict(plan,consent=consent),self.cfg,gateway.check_text)['run']
        self.assertFalse((self.db.root/rid/'base/sample.txt').exists())
        (Path(plan['repo'])/'src/demo.py').write_text('changed')
        with self.assertRaisesRegex(ValueError, 'repository_not_approved'):
            route.check_run(self.db,rid,self.cfg)

    def test_tampered_after_approval_and_disabled_switch(self):
        plan = self.plan()
        consent = cli.dispatch(self.db, 'prepare', plan)['consent_id']
        route.approve(self.db, consent)
        self.cfg['enabled'] = False
        with self.assertRaisesRegex(ValueError, 'dispatch_disabled'):
            cli.dispatch(self.db, 'submit', dict(plan, consent=consent))
        self.cfg['enabled'] = True
        (Path(plan['repo'])/'sample.txt').write_text('different')
        with self.assertRaisesRegex(ValueError, 'repository_not_approved'):
            route.submit(self.db, dict(plan,consent=consent),self.cfg)
        self.assertEqual(route.lookup(self.db,consent)['status'],'approved')

    def test_unapproved_sources_never_fall_back_to_arbitrary_dirs(self):
        plan = self.plan()
        repo = Path(plan['repo'])
        for path in (self.repo,repo.parent,repo/'src',repo.parent/'unrelated',self.root):
            with self.assertRaisesRegex(ValueError,'repository_not_approved'):
                cli.dispatch(self.db,'prepare',dict(plan,repo=str(path)))
        with self.assertRaises(ValueError):
            cli.dispatch(self.db,'prepare',dict(plan,public=False))
        alias = repo.parent / ('0'*64)
        alias.symlink_to(repo)
        self.assertFalse(store.source_allowed(str(alias),self.cfg,self.db.root))
        (repo/'.git').mkdir()
        self.assertFalse(bundles.intact(self.db.root,repo))

    def test_paths_content_size_and_explicit_public_flag(self):
        for path in ('/tmp/a','../a','a/../c','a//b','a/.git/log','a/.env','x.key','HANDOFF.md',
                     '.ssh/settings','x/auth.json','x\\y','a/.codex/config.toml'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.stage([dict(path=path,text='hello')])
        for files in ([],self.files*2, [dict(path='a',text=5)], [dict(path='b',text='x\x00y')],
                      [dict(path='a',text='company confidential')], [dict(path='ok',src='file')]):
            with self.assertRaises((ValueError,gateway.Blocked)):
                self.stage(files)
        with patch.object(workspace, 'MAX_FILE_BYTES', 2), self.assertRaises(ValueError):
            self.stage()
        for flag in (1,False,None):
            with self.assertRaises(ValueError):
                cli.dispatch(self.db,'stage',dict(public=flag,files=self.files))
        self.assertFalse((self.db.root/'bundles').exists())

    def test_restriction_in_code_or_tool_output_is_refused(self):
        snippets = ['labels = r"(示例|内部资料|结束)"', 'print("company confidential")',
                    'notice: 机\u200b密', 'x = "INTERNAL USE ONLY"',
                    'test: \uff23onfidential', 'trace: do not distribute']
        for snippet in snippets:
            with self.subTest(snippet=snippet), self.assertRaisesRegex(gateway.Blocked, 'private_label'):
                self.stage([dict(path='example.py', text=snippet)])
        self.assertFalse((self.db.root/'bundles').exists())
        gateway.check_text('confidence = 0.8')

    def test_docs_and_private_labels_are_refused_before_staging(self):
        for name in ('README.md', 'src/guide.MDX', 'notes.Markdown', 'AGENTS.Md', 'note.MD '):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'markdown_not_allowed'):
                self.stage(self.files + [dict(path=name, text='public')])
        for label in ('# 内部文档', '【公司机密】示例', '公司内部资料', '用途：仅供公司内部使用',
                      '// Private repository', 'For internal use only'):
            with self.subTest(label=label), self.assertRaisesRegex(gateway.Blocked, 'private_label'):
                self.stage([dict(path='src/demo.py', text=label)])
        with self.assertRaisesRegex(ValueError, 'invalid_bundle_path'):
            self.stage([dict(path='src/a',text='ok'),dict(path='src',text='ok')])
        self.assertFalse((self.db.root/'bundles').exists())

    def test_no_private_instructions_in_prepared_scope(self):
        plan = self.plan()
        plan['tasks'][0]['goal'] = '仅供团队内部使用'
        with self.assertRaisesRegex(gateway.Blocked, 'private_label'):
            cli.dispatch(self.db, 'prepare', plan)
        self.assertFalse(route.pending(self.db))

    def test_parallel_restage_is_stable_and_never_returns_text(self):
        with ThreadPoolExecutor(4) as pool:
            results=list(pool.map(lambda _:self.stage(),range(4)))
        self.assertTrue(all(r==results[0] for r in results))
        self.assertNotIn('result = 12',json.dumps(results))
        self.assertEqual(self.stage(self.files[::-1]), results[0])
        self.assertEqual(len(list((self.db.root/'bundles').iterdir())),1)

    def test_dispatch_endpoints(self):
        self.assertEqual(endpoint.request_url(self.cfg['api_base_url']), 'https://api.pirten.com/v1/responses')
        for url in (endpoint.DEFAULT_BASE_URL,endpoint.LEGACY_BASE_URL):
            self.assertTrue(guard.supported_endpoint(dict(self.cfg,api_base_url=url)))
        for url in (None,'','https://example.com/v1','https://api.pirten.com/v1/other'):
            self.assertFalse(guard.dispatch_enabled(dict(self.cfg,api_base_url=url)))
