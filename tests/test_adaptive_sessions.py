"""Offline integration across the scheduler, real database, dialog and public views."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import time
from types import SimpleNamespace
from unittest.mock import patch

from relay import account, allocation, cli, container, coordination, dashboard, engine, gateway, guard
from relay import store, transport
from tests.test_core import Fixture, task
from tests import test_dispatch_concurrency
from tests.test_gateway import base_request, grouped_request, request_bytes, response_object, sse_bytes
from tests.test_handoff import fake_proc


class AutoSlots(Fixture):
    def test_dynamic_cap_and_age(self):
        cfg=dict(follow_platform=True,local_limit=2,cpu_limit=1.5)
        now=datetime.now(account.SHANGHAI_TZ)
        snap=dict(limit=8,in_progress=1,max_limit=32,observed_at=now.isoformat(),ok=True)
        with patch.object(guard.os,'cpu_count',return_value=4):
            self.assertEqual(guard.resource_slots(cfg,3),29)
            self.assertEqual(guard.resource_slots(dict(cfg,follow_platform=False),1),1)
        for cap in (1,2,4,8,16,32,64):
            self.assertEqual(account.effective_limit(cfg,dict(snap,limit=cap),now),min(cap,32))
        for bad in (None,{},dict(snap,ok=False),dict(snap,limit=True),dict(snap,observed_at='2020-01-01')):
            self.assertIsNone(account.effective_limit(cfg,bad,now))
        self.assertEqual(account.effective_limit(dict(cfg,follow_platform=False),None,now),2)
        self.assertIsNone(engine.operator_admission(self.db,cfg))

    def test_dashboard_and_info_agree_with_lease(self):
        cfg=dict(self.cfg,follow_platform=True,auto_start=True,ability_check=True,local_limit=2)
        now=datetime.now(account.SHANGHAI_TZ)
        snap=dict(limit=8,in_progress=1,max_limit=32,observed_at=now.isoformat(),ok=True)
        self.db.meta('account',snap)
        self.db.meta('sampled',now.timestamp())
        self.db.meta('account_sync',dict(state='success',last_success=None))
        state=dict(account=snap, counts={'running':1,'waiting':1})
        def view():
            return dashboard.overview(self.db.root,self.root,state=state,config={'values':cfg},now=now)
        with patch.object(cli,'config',return_value=cfg),patch.object(guard,'ready',return_value=True), \
                patch.object(cli.account_sync,'handle',return_value={}):
            self.assertEqual(cli.dispatch(self.db,'info',{})['limit'],8)
            page=view()
            self.assertEqual(page['dispatch']['local_limit'],8)
            self.assertTrue(all(page['dispatch'][k] for k in ('auto_start','follow_platform','ability_check')))
            self.assertEqual(page['concurrency']['available'],5)
            self.db.meta('account_sync',dict(state='running'))
            self.assertIsNone(cli.dispatch(self.db,'info',{})['limit'])
            self.assertIsNone(view()['concurrency']['available'])
            self.assertIsNone(view()['dispatch']['local_limit'])
            self.db.meta('account_sync',dict(state='success'))
            self.db.meta('sampled',now.timestamp()-65)
            self.assertIsNone(view()['dispatch']['local_limit'])

    def test_actual_daemon_goes_past_cpu_cap_and_defers_after_downgrade(self):
        case=test_dispatch_concurrency.DispatchConcurrency()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.cfg.update(follow_platform=True,cpu_limit=1.5)
        case.cores,case.cap=4,8
        rid=case.batch()
        def checks():
            names=[(rid,n) for n in 'ABC']
            self.assertEqual(case.started,names)
            later=case.submit()
            case.now+=61
            case.cap=1
            yield
            self.assertEqual(case.started,names)
            self.assertEqual(set(case.pending),set(names))
            for key in names:
                case.finish(key)
            yield
            self.assertEqual(case.started,names+[(later,'A')])
        case.run_cycles(checks())


class Adaptive(Fixture):
    def setUp(self):
        super().setUp()
        self.cfg.update(ability_check=True,reasoning_effort='max',degraded_reasoning_effort='high')
        coordination.ensure(self.db)

    def claim(self):
        run=self.submit(dict(task(),priority='important'),dict(task('B','b.py'),priority='simple'))
        return run,[self.db.claim(),self.db.claim()]

    def record(self,key,phase,tokens=21):
        sid=self.db.ledger.current_session(*key)['session_id']
        self.db.reserve(key,1,80)
        self.db.change(key,tokens=tokens)
        req=self.db.ledger.begin_request(sid,meta={'phase':phase})
        self.db.ledger.mark_request(req,sent=1)
        self.db.ledger.finish_request(req,terminal='complete',local_status=200,upstream_status=200,
            delivered=1,usage=dict(input_tokens=tokens,output_tokens=8,total_tokens=tokens+8))
        return sid

    def test_priority_and_legacy_digest(self):
        old=self.spec()
        store.validate(old,self.cfg,gateway.check_text,root=self.db.root)
        self.assertNotIn('priority',old['tasks'][0])
        for bad in (None,'critical',1,False,[]):
            with self.assertRaisesRegex(ValueError,'bad_priority'):
                self.submit(dict(task(),priority=bad))

    def test_effort_counts_separate_request_and_verified_reply_for_each_phase(self):
        run=self.submit()
        key=self.db.claim()
        sid=self.record(key,'assessment')
        allocation.record(self.db,sid,'correct','max','normal')
        for _ in range(3):
            self.record(key,'programming')
        for idx,r in enumerate(self.db.ledger.requests(sid)):
            meta=dict(json.loads(r['meta']),wire_effort='max',reported_effort='xhigh')
            extra={}
            if idx==2:
                extra['usage_verified']=0
            if idx==3:
                meta.update(wire_effort='PRIVATE_SENTINEL',reported_effort='PRIVATE_SENTINEL')
            self.db.ledger.mark_request(r['request_id'],meta=meta,**extra)
        self.db.ledger.begin_request(sid,meta=dict(phase='programming',wire_effort='high'))
        view=cli.status(self.db,run)['jobs'][0]['assessment']
        self.assertEqual(view['effort_counts'],dict(
            assessment=dict(wire_effort={'max':1},reported_effort={'xhigh':1}),
            programming=dict(wire_effort={'max':2},reported_effort={'xhigh':1})))
        self.assertNotIn('PRIVATE_SENTINEL',str(view))
        self.assertEqual(view['programming_calls'],2)
        self.assertEqual(dashboard.session_detail(self.db.root,sid,conf=self.root)['assessment'],view)
        self.assertEqual(dashboard.sessions_page(self.db.root)['sessions'][0]['assessment'],view)

    def test_grading_turn_on_wire_and_ignored_tool_choice(self):
        self.submit()
        key=self.db.claim()
        attempts=[]
        def send(body,_):
            req=json.loads(body)
            attempts.append(req)
            doc=response_object()
            doc['reasoning']={'effort':'xhigh'}
            if len(attempts)==1:
                tool=dict(type='function_call',arguments='{}',name='read_file',call_id='call_a')
                doc['output']=[tool]
                return 200,'text/event-stream',sse_bytes([
                    dict(type='response.output_item.done',output_index=0,item=tool),
                    dict(type='response.completed',response=doc)])
            return 200,'application/json',json.dumps(doc).encode()
        gate=transport.Gate(self.db,key,self.cfg,'fixture',send)
        gate.assessing=True
        status,_,payload=gate.request(request_bytes(dict(grouped_request(),model=self.cfg['model'])))
        self.assertEqual(status,200)
        self.assertTrue(gate.assessment_tool_attempt)
        self.assertNotIn(b'function_call',payload)
        self.assertEqual(attempts[0]['tool_choice'],'none')
        self.assertNotIn('tools',attempts[0])
        self.assertNotIn('instructions',attempts[0])
        self.assertEqual(attempts[0]['input'],grouped_request()['input'])
        self.assertEqual(gate.meta['assessment_format'],'grouped')
        self.assertEqual(attempts[0]['reasoning']['effort'],'max')
        self.assertEqual(gate.meta['wire_effort'],'max')
        self.assertEqual(gate.meta['reported_effort'],'xhigh')
        self.assertEqual(gate.meta['phase'],'assessment')
        gateway.prepare(json.dumps(attempts[0]).encode())
        gate.assessing=False
        gate.reasoning_effort='high'
        self.assertEqual(gate.request(request_bytes(dict(grouped_request(),model=self.cfg['model'])))[0],200)
        self.assertEqual(attempts[1]['reasoning']['effort'],'high')
        self.assertEqual(attempts[1]['input'][0]['type'],'additional_tools')
        self.assertEqual(gate.meta['phase'],'programming')

    def test_legacy_assessment_still_removes_executable_tools(self):
        self.submit()
        key=self.db.claim()
        attempts=[]
        def send(body,_):
            attempts.append(json.loads(body))
            return 200,'application/json',json.dumps(response_object()).encode()
        gate=transport.Gate(self.db,key,self.cfg,'fixture',send)
        gate.assessing=True
        self.assertEqual(gate.request(request_bytes(dict(base_request(),model=self.cfg['model'])))[0],200)
        self.assertEqual(attempts[0]['tools'],[])
        self.assertEqual(attempts[0]['tool_choice'],'none')
        self.assertEqual(gate.meta['assessment_format'],'legacy')

    def test_assessment_and_programming_in_one_thread(self):
        from relay.assessment import QUESTION
        for answer,expected in [('21','correct'),('19','incorrect'),('', 'invalid')]:
            with self.subTest(answer=answer):
                self.submit()
                key=self.db.claim()
                sid=self.record(key,'assessment')
                gate=SimpleNamespace(warning=False,stop=None)
                def assign(grade):
                    self.assertEqual(grade,expected)
                    self.assertIsNone(coordination.stage_for_session(self.db,sid))
                    stage=coordination.record_dispatch(self.db,key,task(),'real assignment')
                    return key,'real assignment',allocation.choose_effort(self.cfg,grade),stage
                events=[dict(id=1,result={}),dict(id=2,result={'thread':{'id':'tid'}})]
                for n,msg in enumerate((answer,'DONE tested')):
                    events.append(dict(id=3,result={'turn':{'id':'turn%d'%n}}))
                    if n:
                        events.append(dict(method='item/completed',params={'item':{'type':'commandExecution'}}))
                    events.extend([dict(method='item/completed',params={'item':{'type':'agentMessage','text':msg}}),
                        dict(method='turn/completed',params={'turn':{'status':'completed'}})])
                proc=fake_proc(events)
                result=container.dialog(proc,self.db,key,self.cfg,gate,'hidden',time.monotonic()+5,assign=assign)
                self.assertEqual(result,('done','DONE tested'))
                turns=[m['params'] for m in map(json.loads,proc.stdin.getvalue().splitlines()) if m['method']=='turn/start']
                self.assertEqual([m['input'][0]['text'] for m in turns],[QUESTION,'real assignment'])
                self.assertEqual({t['threadId'] for t in turns},{'tid'})
                self.assertEqual(gate.reasoning_effort,'max' if expected=='correct' else 'high')
                self.assertEqual(coordination.stage_for_session(self.db,sid)['status'],'delivered')
                self.db.finish(key,'done','verified')

    def test_rebind_only_fresh_seats_and_keep_thread_usage_history(self):
        run,keys=self.claim()
        original={key[1]:self.db.ledger.current_session(*key)['session_id'] for key in keys}
        groups=allocation.batches(self.db,[(key,self.cfg) for key in keys])
        self.assertIs(groups[keys[0]],groups[keys[1]])
        seen={}
        def fake(db,key,cfg,secret,work,gate_dir,prompt,review=None,assign=None):
            name=key[1]
            sid=self.record(key,'assessment',101 if name=='A' else 202)
            db.ledger.update_session(sid,thread_id='tid-'+name)
            # An open directory fd plays the same role as Docker's bind mount.
            import os
            fd=os.open(work,os.O_RDONLY|os.O_DIRECTORY)
            try:
                actual,body,effort,stage=assign('incorrect' if name=='A' else 'correct')
                self.assertEqual(stage['session_id'],sid)
                self.assertEqual(stage['task'],actual[1])
                spec=json.loads(body.split('Task data: ')[1])
                self.assertEqual(spec['name'],actual[1])
                seen[actual]=(sid,effort,db.get(actual)['tokens'])
                target=spec['write'][0]
                with os.fdopen(os.open(target,os.O_WRONLY|os.O_TRUNC,dir_fd=fd),'w') as f:
                    f.write('answer = 3\n')
                self.record(actual,'programming')
                self.db.change(actual,tools=1)
                return 'done','DONE tested'
            finally:
                os.close(fd)
        with patch.object(container,'run',side_effect=fake),patch.object(container,'verify',return_value=0):
            with ThreadPoolExecutor(2) as pool:
                futures=[pool.submit(engine.job,self.db,key,self.cfg,'example',groups[key]) for key in keys]
                for f in futures:
                    self.assertEqual(f.result(timeout=10),run)
            engine.integrate(self.db,run,self.cfg)
        self.assertEqual(seen,{keys[0]:(original['B'],'max',202),keys[1]:(original['A'],'high',101)})
        self.db=store.Store(self.db.root)
        result=cli.dispatch(self.db,'collect',dict(run=run))
        self.assertEqual(result['integration']['state'],'verified')
        for job in result['jobs']:
            is_a=job['name']=='A'
            other='B' if is_a else 'A'
            sid=original[other]
            self.assertEqual(job['thread_id'],'tid-'+other)
            self.assertEqual(job['session_id'],sid)
            self.assertEqual(job['assessment'],dict(grade='correct' if is_a else 'incorrect',
                priority='important' if is_a else 'simple',effort='max' if is_a else 'high',programming_calls=1))
            self.assertEqual(self.db.ledger.session(sid)['legacy_tools'],1)
            self.assertEqual(self.db.ledger.session(sid)['state'],'done')
            self.assertEqual(dashboard.session_detail(self.db.root,sid,conf=self.root)['assessment'],job['assessment'])
            view=dashboard.sessions_page(self.db.root)
            self.assertEqual(next(s for s in view['sessions'] if s['session_id']==sid)['assessment'],job['assessment'])
            self.assertEqual(next(s for s in result['history'] if s['name']==job['name'])['session_id'],sid)
        self.assertEqual(len(self.db.ledger.sessions(run=run)),2)

    def test_rolled_back_allocation_uses_original_task_and_thread(self):
        from relay.assessment import BatchCommitError
        run,keys=self.claim()
        original=self.db.ledger.current_session(*keys[0])['session_id']
        def failed(name,grade):
            raise BatchCommitError(ValueError('seat_changed'))
        def fake(db,key,cfg,secret,work,gate_dir,prompt,review=None,assign=None):
            self.record(key,'assessment')
            actual,body,effort,stage=assign('incorrect')
            self.assertEqual(actual,keys[0])
            self.assertEqual(stage['session_id'],original)
            self.assertIn('important',body)
            self.assertEqual(effort,'high')
            (db.root/run/'A'/'s1'/'work'/'a.py').write_text('x = 99\n')
            return 'done','DONE fixed'
        with patch.object(container,'run',side_effect=fake):
            result=engine.execute(self.db,keys[0],self.cfg,'test',verify=lambda *_:0,
                                  batch=SimpleNamespace(arrive=failed))
        self.assertEqual(result,('done','verified'))
        self.assertEqual(self.db.ledger.session(original)['task'],'A')
        self.assertTrue(any(event['summary']=='allocation_commit_failed'
                            for event in self.db.ledger.events(original)))

    def test_short_thread_after_three_checks_gets_evidence_review_in_place(self):
        from tests.test_handoff import events_for_report
        self.submit()
        key=self.db.claim()
        sid=self.record(key,'programming')
        gate=SimpleNamespace(ledger=self.db.ledger,warning=False,stop=None)
        events=events_for_report()
        for i in range(3,7):
            events += [dict(id=3,result={'turn':{'id':f'turn-{i}'}}),
                       dict(method='item/completed',params={'item':{'type':'commandExecution'}}),
                       dict(method='item/completed',params={'item':{'type':'agentMessage','text':f'DONE checked {i}'}}),
                       dict(method='turn/completed',params={'turn':{'status':'completed'}})]
        replies=[]
        def review(text):
            replies.append(text)
            if len(replies)==2:
                for _ in range(15):
                    self.record(key,'programming')
            return {'text':'Verify the missing equality case in the existing test module.'}
        proc=fake_proc(events)
        result=container.dialog(proc,self.db,key,self.cfg,gate,'initial',time.monotonic()+10,review=review)
        self.assertEqual(result,('done','DONE checked 6'))
        self.assertEqual(len(replies),2)
        turns=[m['params'] for m in map(json.loads,proc.stdin.getvalue().splitlines()) if m['method']=='turn/start']
        self.assertEqual({m['threadId'] for m in turns},{'thread-r5'})
        self.assertEqual(len(turns),6)
        self.assertEqual(len([e for e in self.db.ledger.events(sid) if e['outcome']=='acceptance']),3)
        self.assertEqual(self.db.get(key)['humans'],0)

    def test_new_verification_evidence_can_reopen_a_short_review_without_new_patch(self):
        from tests.test_handoff import HandoffCase
        self.submit()
        key=self.db.claim()
        sid=self.db.ledger.current_session(*key)['session_id']
        def fake(db,key,cfg,secret,work,gate_dir,prompt,review=None):
            (work/'a.py').write_text('x = 8\n')
            for n in range(1,3):
                self.record(key,'programming')
                db.change(key,tools=n)
                self.assertIn('text',review(f'Checked edge case {n}'))
            return 'done','DONE checked'
        with patch.object(container,'run',side_effect=fake), \
                patch.object(coordination,'wait_for_answer',HandoffCase().auto_answer()):
            result=engine.execute(self.db,key,dict(self.cfg,ability_check=False),'test',verify=lambda *_:0)
        self.assertEqual(result,('done','verified'))
        ev=coordination.latest_review(self.db,sid)['evidence']
        self.assertEqual((ev['tools'],ev['programming_calls'],ev['short_session_risk']),(2,2,True))

    def test_invalid_commit_cannot_partially_swap(self):
        run,keys=self.claim()
        seats={k[1]:self.record(k,'assessment') for k in keys}
        for name,sid in seats.items():
            self.db.ledger.update_session(sid,thread_id='tid-'+name)
        self.db.change(keys[1],state='waiting',question='waiting')
        with self.assertRaisesRegex(ValueError,'seat_changed'):
            allocation.rebind(self.db,run,seats,{'A':'B','B':'A'})
        self.assertEqual([self.db.ledger.session(s)['task'] for s in seats.values()],['A','B'])
        self.assertEqual(allocation.batches(self.db,[(k,dict(self.cfg,authorization={'vision':True})) for k in keys]),{})

    def test_short_thread_gains_real_acceptance_tasks_and_resume_carries_the_grade(self):
        self.submit()
        key=self.db.claim()
        sid=self.record(key,'assessment')
        allocation.record(self.db,sid,'incorrect','high','normal')
        gate=SimpleNamespace(sid=sid,ledger=self.db.ledger,warning=False,stop=None)
        for _ in range(15):
            self.record(key,'programming')
        follow=container.extra_acceptance(self.db,key,gate,0)
        self.assertIn(task()['verify'],follow)
        self.assertIn('oracle',follow)
        self.assertNotEqual(follow,container.extra_acceptance(self.db,key,gate,1))
        self.assertEqual(self.db.get(key)['humans'],0)
        gate.warning=True
        self.assertIsNone(container.extra_acceptance(self.db,key,gate,0))
        gate.warning=False
        self.record(key,'programming')
        self.assertIsNone(container.extra_acceptance(self.db,key,gate,0))
        meta={}
        cfg=allocation.carry(self.db,self.db.ledger.session(sid),meta,self.cfg)
        self.assertEqual(cfg['reasoning_effort'],'high')
        self.assertEqual(meta['prior_programming_calls'],16)
        self.assertEqual(meta['assessment']['grade'],'incorrect')
