"""All tests use temporary synthetic input and injected doubles. No real browser or docker."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import json
import os
import shutil
import tempfile
import threading
import time
import tomllib
import unittest

from relay.store import Store,validate

def seed(repo,dest,paths,scan):
    dest.mkdir()
    (dest/'a.py').write_text('x = 1\n')
    (dest/'b.py').write_text('y = 1\n')

def task(name='A',write='a.py',deps=None):
    return dict(name=name,goal='change a value',verify='python3 -m unittest',write=[write],deps=deps or [])

class Fixture(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.db=Store(self.root/'store')
        self.repo=self.root/'project'
        (self.repo/'.git').mkdir(parents=True)
        self.cfg=tomllib.loads(Path('deploy/relay.toml').read_text())
        self.cfg.update(enabled=True,model='test-model',public_repositories=[str(self.repo)])
    def spec(self,*tasks):
        return dict(repo=str(self.repo),public=True,paths=['a.py','b.py'],tasks=list(tasks or [task()]))
    def submit(self,*tasks):
        return self.db.submit(self.spec(*tasks),self.cfg,lambda _:None,seed)
class Core(Fixture):
    def test_default_closed(self):
        cfg=tomllib.loads(Path('deploy/relay.toml').read_text())
        self.assertFalse(cfg['enabled'])
        self.assertEqual(cfg['public_repositories'],[])
        with self.assertRaises(ValueError):
            validate(self.spec(),cfg,lambda _:None)
    def test_validation(self):
        for bad in [task(write='../x'),task(deps=['A']),task(write='b.py/key/../bad')]:
            with self.assertRaises(ValueError):
                self.submit(bad)
        with self.assertRaises(ValueError):
            self.submit(task(),task())
    def test_parallel(self):
        rid=self.submit(task(),task('B','b.py'),task('C'))
        with ThreadPoolExecutor(4) as pool:
            keys=list(pool.map(lambda _:self.db.claim(), range(4)))
        self.assertCountEqual(keys,[(rid,'A'),(rid,'B'),None,None])
        self.db.finish((rid,'A'),'done','')
        self.assertEqual(self.db.claim(),(rid,'C'))
    def test_budget_race_and_restart(self):
        self.submit()
        key=self.db.claim()
        for _ in range(79):
            self.db.reserve(key,1,80)
        def attempt(_):
            try:
                return self.db.reserve(key,1,80)
            except ValueError:
                return None
        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(attempt,range(2)),[80,None])
        self.db=Store(self.db.root)
        self.assertEqual(self.db.recover(),[key])
        self.assertEqual(self.db.get(key)['calls'],80)
        self.assertIsNone(self.db.claim())
    def test_question_and_cancel(self):
        rid=self.submit(task(),task('B','b.py',['A']))
        k=self.db.claim()
        self.db.change(k,state='waiting',question='continue?')
        n=self.db.get(k)['version']
        self.db.answer(k,n,'yes',lambda _:None)
        self.assertEqual(self.db.get(k)['humans'],0)
        with self.assertRaises(ValueError):
            self.db.answer(k,n,'yes',lambda _:None,True)
        self.db.cancel(rid)
        self.db.finish(k,'done','')
        self.assertEqual([x['state'] for x in self.db.show(rid)['jobs']],['cancelled']*2)
    def test_dependency_block(self):
        self.submit(task(),task('B','b.py',['A']))
        self.db.finish(self.db.claim(),'failed','failed')
        self.assertIsNone(self.db.claim())
        self.assertEqual(self.db.show(self.rid())['jobs'][1]['state'],'blocked')
    def rid(self):
        with self.db.tx() as sql:
            return sql.execute('SELECT id FROM runs').fetchone()[0]

class Integration(Fixture):
    def test_mcp_offline(self):
        from relay import cli
        init=cli.response(self.db,dict(id=0,method='initialize'))
        self.assertIn('tools',init['result']['capabilities'])
        names={t['name'] for t in cli.response(self.db,dict(id=1,method='tools/list'))['result']['tools']}
        self.assertEqual(len(names),18)
        self.assertTrue({'monitor','wait_event','notices','notices_ack'} <= names)
        self.assertIn('dispatch_plan',names)
        self.assertIn('account_refresh',names)
        self.assertTrue({'stage','prepare','reviews','review_claim','review_answer'}<=names)
        self.assertNotIn('approve',names)
        self.assertNotIn('revoke',names)
        with patch.object(cli,'config',return_value={'enabled':False}):
            result=cli.response(self.db,dict(id=2,method='tools/call',params=dict(name='submit',arguments=self.spec())))
        self.assertTrue(result['result']['isError'])
    def test_transport_boundaries(self):
        from relay import transport
        self.submit()
        key=self.db.claim()
        self.cfg.update(handoff_at=4,stop_at=6)
        sent=[]
        def send(data,secret):
            sent.append(1)
            return 200,'text/event-stream',b'demo'
        gate=transport.Gate(self.db,key,self.cfg,'synthetic',send)
        data=json.dumps(dict(model=self.cfg['model'],instructions='test',stream=True,
                             input=[dict(type='message',role='user',content='hello')])).encode()
        with patch.object(transport.gateway,'finish',return_value={'input_tokens':10,'total_tokens':12}):
            for i in range(6):
                self.assertEqual(gate.request(data)[0],200)
                self.assertEqual(gate.warning,i>=3)
            self.assertEqual(gate.request(data)[0],400)
        self.assertEqual(len(sent),6)
        self.assertEqual(self.db.get(key)['calls'],6)
    def test_notice_follows_tool_result_on_last_request_and_is_revalidated(self):
        from relay import transport
        self.submit()
        self.cfg.update(handoff_at=1, stop_at=2)
        payloads=[]
        def send(body,secret):
            payloads.append(json.loads(body))
            return 200,'application/json',json.dumps(dict(id='resp_test',status='completed',
                output=[dict(type='message',role='assistant',content=[dict(type='output_text',text='HANDOFF progress')])],
                usage=dict(input_tokens=100,output_tokens=20,total_tokens=120))).encode()
        gate=transport.Gate(self.db,self.db.claim(),self.cfg,'synthetic',send)
        data=dict(model=self.cfg['model'],instructions='test',stream=True,
                  input=[dict(type='message',role='user',content='review')])
        with patch.object(transport.gateway,'prepare',wraps=transport.gateway.prepare) as scan:
            self.assertEqual(gate.request(json.dumps(data).encode())[0],200)
            data['input'].extend([dict(type='function_call',name='test',call_id='call_1',arguments='{}'),
                                  dict(type='function_call_output',call_id='call_1',output='tested')])
            self.assertEqual(gate.request(json.dumps(data).encode())[0],200)
            self.assertEqual(json.loads(scan.call_args.args[0]),payloads[-1])
        self.assertEqual(len(payloads),2)
        self.assertEqual(len(payloads[0]['input']),1)
        self.assertEqual(payloads[1]['input'][:-1],data['input'])
        notice=payloads[1]['input'][-1]
        self.assertEqual(notice['role'],'developer')
        self.assertIn('HANDOFF',notice['content'][0]['text'])
        self.assertTrue(gate.meta['budget_notice'])
        self.assertEqual(gate.stop,'budget_limit')

    def test_delta_charges_replacements_repetitions_and_long_message_growth(self):
        from relay import transport
        def blocks(*contents):
            return transport.context_blocks(dict(input=[
                dict(type='message',role='user',content=text) for text in contents]))
        original='中文'*2000
        def added(*contents):
            diff=blocks(*contents)-blocks(original)
            return sum(n*copies for (_,n),copies in diff.items())
        self.assertEqual(added(original),0)
        self.assertGreaterEqual(added(original,original),len(original.encode()))
        self.assertGreaterEqual(added('内容'*2000),len(original.encode()))
        self.assertTrue(3<=added(original+'增')<1200)

    def test_oversized_preflight(self):
        from relay import transport
        self.submit()
        key=self.db.claim()
        gate=transport.Gate(self.db,key,self.cfg,'synthetic',lambda *_: self.fail('sent'))
        data=json.dumps(dict(model=self.cfg['model'],instructions='test',stream=True,
                             input=[dict(type='message',role='user',content='x'*200000)])).encode()
        self.assertEqual(gate.request(data)[0],400)
        self.assertEqual(gate.stop,'context_limit')
        self.assertEqual(self.db.get(key)['calls'],0)
    def test_container_policy(self):
        from relay import container
        args=container.flags(('abcd','task'),Path('/workcopy'),'image',Path('/gatecopy'))
        self.assertEqual(args[args.index('--network')+1],'none')
        self.assertIn('--cap-drop=ALL',args)
        self.assertFalse(any('docker.sock' in s or 'key' in s for s in args))
    def test_handoff_and_merge(self):
        from relay import engine
        rid=self.submit()
        key=self.db.claim()
        def first(db,k,cfg,secret,work,gate,prompt):
            (work/'a.py').write_text('x = 2\n')
            return 'handoff','review value'
        def second(db,k,cfg,secret,work,gate,prompt):
            self.assertIn('review value',(work/'HANDOFF.md').read_text())
            self.assertEqual((work/'a.py').read_text(),'x = 2\n')
            (work/'a.py').write_text('x = 3\n')
            return 'done','DONE updated value'
        verify=lambda *_:0
        for i,f in enumerate([first,second],1):
            self.assertEqual(self.db.get(key)['session'],i)
            state,why=engine.execute(self.db,key,self.cfg,'synthetic',f,verify)
            self.db.finish(key,state,why)
            if i==1:
                self.assertEqual(state,'queued')
                self.assertEqual(self.db.claim(),key)
        engine.integrate(self.db,rid,self.cfg,verify)
        folder=self.db.root/rid
        self.assertEqual(json.loads((folder/'integration.json').read_text())['state'],'verified')
        self.assertEqual((folder/'merged/a.py').read_text(),'x = 3\n')
        self.assertEqual((folder/'base/a.py').read_text(),'x = 1\n')
        self.assertFalse((self.repo/'a.py').exists())
    def test_conflict(self):
        from relay import engine
        rid=self.submit()
        key=self.db.claim()
        self.db.finish(key,'done','')
        with patch.object(engine.workspace,'apply_patch',side_effect=ValueError()):
            engine.integrate(self.db,rid,self.cfg,lambda *_:0)
        self.assertEqual(json.loads((self.db.root/rid/'integration.json').read_text())['state'],'blocked')

class OfflineChecks(Fixture):
    def test_credential_nested_scrubbed_before_sender(self):
        from relay import transport
        self.submit()
        key=self.db.claim()
        attempts=[]
        def send(body, secret):
            attempts.append(json.loads(body))
            return 200,'application/json',json.dumps(dict(status='completed',output=[],
                usage=dict(input_tokens=8,output_tokens=3,total_tokens=11))).encode()
        gate=transport.Gate(self.db,key,self.cfg,'fixture',send)
        data=dict(model=self.cfg['model'],instructions='Test fixture',stream=True,
                  input=[dict(type='message',role='user',content='Test')],metadata={'password':'fixture'})
        self.assertEqual(gate.request(json.dumps(data).encode())[0],200)
        self.assertEqual(len(attempts),1)
        self.assertIsNone(attempts[0]['metadata']['password'])
        self.assertEqual(gate.meta['redactions']['request'], {'credential':1})
        self.assertEqual(self.db.get(key)['calls'],1)
    def test_buffered_usage(self):
        from relay import transport
        self.submit()
        key=self.db.claim()
        data=dict(model=self.cfg['model'],instructions='Example',stream=True,
                  input=[dict(type='message',role='user',content='Test')])
        reply=dict(status='completed',output=[],usage=dict(input_tokens=8,output_tokens=3,total_tokens=11))
        def send(body,secret):
            self.assertEqual(json.loads(body),data)
            return 200,'text/event-stream',('data: '+json.dumps(dict(type='response.completed',response=reply))+'\n\n').encode()
        gate=transport.Gate(self.db,key,self.cfg,'fixture',send)
        self.assertEqual(gate.request(json.dumps(data).encode())[0],200)
        self.assertEqual(self.db.get(key)['tokens'],8)
        del reply['usage']
        self.assertEqual(gate.request(json.dumps(data).encode())[0],400)
        self.assertEqual(gate.stop,'usage_unknown')
        self.assertEqual(self.db.get(key)['calls'],2)
    def test_snapshot_and_forecast(self):
        from relay import engine
        from datetime import datetime
        snap=dict(observed_at=datetime.now().astimezone().isoformat(),ok=True,pass_rate='100%',
                  judged=5,limit=2,in_progress=0,max_limit=32,passed=5,failed=0,next_review=5,threshold_percent=80,
                  effective_tier='new',authorization_status='active',inherited=True,amount_cents=60000,
                  balance_basis='inherited_lifetime_bound',lifetime_cost_micros=0,current_period_balance_cents=60000)
        self.cfg.update(local_limit=8)
        with patch.object(engine.account,'read_status',return_value=snap) as read:
            self.assertEqual(engine.available(self.db,self.cfg,0),2)
            self.assertEqual(engine.available(self.db,self.cfg,1),1)
            self.assertEqual(read.call_count,1)
        self.assertEqual(self.db.meta('forecast')['suggested_limit'],8)
        self.assertEqual(self.db.meta('boundary'),5)
    def test_diagnostics(self):
        from relay.container import clean_output
        self.assertEqual(clean_output(b'error 500\npassword: synthetic\n'), 'error 500\n[REDACTED]\n')
        self.assertNotIn('sample',clean_output(b'-----BEGIN PRIVATE KEY-----\nsample'))
        self.assertNotIn('sample',clean_output(b'sample'*20000))
    def test_guest_copy(self):
        from relay.container import verification_copy
        src=self.root/'candidate'
        dest=self.root/'view'
        seed(None,src,[],None)
        (src/'a.py').chmod(0o600)
        verification_copy(src,dest)
        self.assertTrue((dest/'a.py').stat().st_mode & 4)
        self.assertFalse((src/'a.py').stat().st_mode & 4)
    def test_scope_and_duplicate_names(self):
        from relay import workspace
        for name in ['base','MERGED']:
            with self.assertRaises(ValueError):
                self.submit(task(name))
        with self.assertRaises(ValueError):
            self.submit(task('Case'),task('case'))
        (self.repo/'link').symlink_to(self.root)
        (self.root/'fixture').write_text('synthetic')
        with patch.object(workspace,'_ls_tracked',return_value=set()):
            with self.assertRaises(workspace.InvalidPathError):
                workspace.export(self.repo,self.root/'out',['link/fixture'],lambda _:None)
    def test_simulated_appserver(self):
        from relay import container
        import io
        self.submit()
        key=self.db.claim()
        self.db.reserve(key,1,80)
        events=[dict(id=1,result={}),dict(id=2,result={'thread':{'id':'thread'}}),
            dict(id=3,result={'turn':{'id':'turn'}}),
            dict(method='item/completed',params={'item':{'type':'commandExecution'}}),
            dict(method='item/completed',params={'item':{'type':'agentMessage','text':'DONE verified example'}}),
            dict(method='turn/completed',params={'turn':{'status':'completed'}})]
        p=SimpleNamespace(stdin=io.BytesIO(),stdout=io.BytesIO(b''.join(
            (json.dumps(e)+'\n').encode() for e in events)))
        result=container.dialog(p,self.db,key,self.cfg,SimpleNamespace(stop=None,warning=False),
            'Synthetic example',time.monotonic()+3)
        self.assertEqual(result,('done','DONE verified example'))
        self.assertEqual(self.db.get(key)['tools'],1)
        start=next(m['params'] for m in map(json.loads,p.stdin.getvalue().splitlines())
                   if m['method']=='thread/start')
        self.assertIs(start['config']['agents']['enabled'],False)
