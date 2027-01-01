"""Small local MCP stdio adapter. The administrator enables dispatch out of band."""
import json
import os
from pathlib import Path
import sys
import time

from . import account, account_sync, allocation, bundles, guard, coordination, gateway, notices, route, workspace, recovery
from .store import Store, config, TERMINAL_WITHOUT_RESULT

def schema(props,required=None):
    return dict(type='object',additionalProperties=False,properties=props,
                required=list(props) if required is None else required)

S={'type':'string'}
L={'type':'array','items':S}
RUN={'run':S}
TASK=schema(dict(name=S,goal=S,write=L,verify=S,deps=L,
                 priority={'type':'string','enum':['important','normal','simple'],
                           'description':'Rank among interchangeable tasks. Omitted means normal.'},
                 handoff_mode={'type':'string','enum':['auto','manual'],
                               'description':'Continue in a fresh session (auto, default) or return a verified checkpoint for manual pickup.'}),['name','goal','write','verify'])
SCOPE=dict(repo=S,public={'type':'boolean'},paths=L,tasks={'type':'array','items':TASK})
COMMANDS={
    'info':('Show mode and last account snapshot without opening a browser.',schema({})),
    'account_refresh':('Only when the user requests current account data, queue one read of account '
                       'statistics in the dedicated signed-in Pirten browser. No model or dispatch. '
                       'Check info.account_sync for completion.', schema({})),
    'stage':('Stage only public code and test data. Never include project documents, Markdown or private data. No host file reads, '
              'approval or dispatch. Pass the returned repo and paths to dispatch_plan or prepare.',
              schema(dict(public={'type':'boolean'},files={'type':'array',
                    'items':schema(dict(path=S,text=S)), 'minItems':1,'maxItems':100}))),
    'dispatch_plan':('Check and start an explicitly requested public Relay plan under the local auto-start policy. '
                      'Review scope, priority, dependencies and checks first. Never repeat a submitted plan.',
                      schema(dict(**SCOPE,plan_id=S,plan_version=S,source={'type':'string','enum':['plan']},source_id=S,
                                  vision={'type':'boolean'},confirm_untracked={'type':'boolean'}),
                             ['repo','public','paths','tasks','plan_id','plan_version','source'])),
    'prepare':('Request a pending consent for an exact dispatch scope. Records a material-bound '
               'plan reference but never approves it; a trusted administrator must approve '
               'the redacted request before submit.',
               schema(dict(**SCOPE,plan_id=S,plan_version=S,source=S,source_id=S,
                           vision={'type':'boolean'},confirm_untracked={'type':'boolean'}),
                      ['repo','public','paths','tasks','plan_id','plan_version','source'])),
    'submit':('Submit explicitly public material for isolated execution. Dependencies must precede a task.',
              schema(dict(**SCOPE,consent=S,plan_id=S,plan_version=S,source=S,source_id=S),
                     ['consent','repo','public','paths','tasks','plan_id','plan_version','source'])),
    'status':('Inspect tasks, session counters, interruptions (paused tasks include reasons), and locally synced Pirten verdicts (judgment_sync).',schema(RUN)),
    'wait':('Wait for a state change, question, interruption or completion, up to 40 seconds.',
            schema(dict(**RUN,seconds={'type':'integer'}),['run'])),
    'wait_event':('Wait for actionable changes using an opaque cursor. Ignore progress counters. Up to 40 seconds.',
                  schema(dict(**RUN,cursor=S,seconds={'type':'integer','minimum':0,'maximum':40}),['run'])),
    'monitor':('Monitor a run locally. Return only actionable changes or a heartbeat. Use the CLI for longer waits.',
               schema(dict(**RUN,cursor=S,seconds={'type':'integer','minimum':1,'maximum':40}),['run'])),
    'answer':('Forward an actual decision using the displayed question version.',
              schema(dict(**RUN,name=S,version={'type':'integer'},text=S))),
    'cancel':('Cancel queued, paused and running tasks for one run.',schema(RUN)),
    'collect':('Return local artifact paths and independent check outcomes.',schema(RUN)),
    'reviews':('List main-controller review requests: state, evidence version and question.',
               schema(dict(run=S,status=S,limit={'type':'integer'},html={'type':'boolean'}),[])),
    'review_claim':('Claim a pending review, optionally with a 300s lease. Renew or take over after expiry with review, owner and version.',schema(dict(**RUN,review=S,owner=S,version={'type':'integer'}),[])),
    'review_answer':('Answer one review request with a concrete instruction and its version.',
                     schema(dict(review=S,version={'type':'integer'},text=S,owner=S),['review','version','text'])),
    'notices':('List controller notices: redacted, deduplicated fault/recovery/pause summaries. '
               'Reading never acknowledges them; use notices_ack for that.',
               schema(dict(run=S,task=S,after={'type':'integer','minimum':0},
                           limit={'type':'integer','minimum':1,'maximum':200},
                           acknowledged={'type':'boolean'},category=S,kind=S,severity=S,state=S),[])),
    'notices_ack':('Acknowledge controller notices by explicit IDs, optionally restricted to one run. '
                   'Acknowledged faults stay quiet until a new episode or an escalation.',
                   schema(dict(ids={'type':'array','items':S,'maxItems':200},
                               run=S),['ids'])),
}

# Never echo file names, model output, config data or arbitrary exceptions.
PUBLIC_ERRORS = {
    'markdown_not_allowed', 'empty_material', 'private_label', 'invalid_bundle',
    'invalid_bundle_path', 'bundle_too_large', 'bundle_changed', 'dispatch_disabled',
    'relay_not_ready', 'untracked_confirmation_required', 'destination_changed', 'reasoning_integrity',
    'vision_unavailable', 'vision_disabled', 'consent_revoked', 'consent_not_approved',
    'consent_already_used', 'material_changed', 'plan_mismatch', 'stale_question',
    'policy_auto_start_disabled', 'bad_priority', 'policy_source_required', 'policy_public_required',
    'duplicate_task_existing_run','overlapping_active_work',
    'review_owned', 'lease_expired', 'policy_revoked', 'policy_plan_changed', 'policy_consent_exists', 'invalid_arguments',
    'baseline_changed', 'bad_scope', 'bad_name', 'bad_tasks', 'write_outside_scope',
    'dependencies_must_precede_task', 'repository_not_approved', 'stale_version', 'session_closed', 'artifact_changed',
}


def status(db,run):
    from . import judgment, retention, notices, reasoning
    notices.sync_account(db)
    result=db.show(run)
    sessions={(s['task'],s['ordinal']):s for s in db.ledger.sessions(run=run,limit=1000)}
    grades = judgment.public_states(db.root, {s['session_id'] for s in sessions.values()})
    audits = reasoning.audits(db.root, [s['session_id'] for s in sessions.values()])
    views={}
    def details(session):
        sid=session['session_id']
        if sid not in views:
            rows=db.ledger.requests(sid)
            fields={'reasoning_integrity':reasoning.summary(session,rows,audits.get(sid))}
            handoff=allocation.handoff_view(rows)
            if handoff:
                fields['handoff']=handoff
            if 'assessment' in (session.get('meta') or ''):
                fields['assessment']=allocation.summary(session,rows)
            views[sid]=fields
        return views[sid]
    for item in result['history']:
        session=sessions.get((item['name'],item['n']))
        if not session:
            continue
        sid = session['session_id']
        item['session_id']=sid
        item['thread_id']=session.get('thread_id')
        item.update(details(session))
        if sid in grades:
            item['judgment_sync'] = grades[sid]
    for job in result['jobs']:
        if job['session']:
            current=sessions.get((job['name'],job['session']))
            cooling=retention.public_status(db.root,current['session_id']) if current else None
            if cooling:
                job['retention']=cooling
            if current and current['session_id'] in grades:
                job['judgment_sync'] = grades[current['session_id']]
            if current:
                job['session_id']=current['session_id']
                job['thread_id']=current.get('thread_id')
                job.update(details(current))
                try:
                    meta=json.loads(current.get('meta') or '{}')
                except (ValueError, TypeError):
                    meta={}
                if (isinstance(meta,dict) and isinstance(meta.get('resume_from'),str)
                        and type(meta.get('prior_calls')) is int and meta['prior_calls']>0):
                    job['resume_from']=meta['resume_from']
                    job['thread_calls']=meta['prior_calls']+job['calls']
    path=db.root/run/'integration.json'
    if path.is_file():
        result['integration']=json.loads(path.read_text())
    if 'integration' in result:
        result['integration_state'] = result['integration'].get('state', 'unknown')
    else:
        states = {j['state'] for j in result['jobs']}
        result['integration_state'] = ('unavailable' if states.intersection(TERMINAL_WITHOUT_RESULT)
                                       else 'pending' if states == {'done'} else 'waiting')
    result['coordination']=coordination.summary(db,run)
    result['notices']=notices.list_notices(db,run=run,acknowledged=False,limit=100)['notices']
    result['notice_summary']=notices.summary(db,run)
    return result

def dispatch(db,name,args,human=False):
    definition=COMMANDS[name][1]
    if not isinstance(args,dict) or set(args)-definition['properties'].keys() or not set(definition['required'])<=args.keys():
        raise ValueError('invalid_arguments')
    if name=='info':
        notices.sync_account(db)
        cfg=config()
        with db.tx() as sql:
            recent=[r[0] for r in sql.execute('SELECT id FROM runs ORDER BY created DESC LIMIT 10')]
            paused=[recovery.describe(row) for row in sql.execute(
                recovery.QUERY+" AND j.state='paused' ORDER BY j.rowid DESC LIMIT 32")]
        snap=account_sync.dispatch_snapshot(db,cfg.get('account_interval',60)) if cfg.get('follow_platform') else None
        limit=account.effective_limit(cfg,snap,None)
        from . import quota_ledger
        return dict(enabled=cfg['enabled'],paused_tasks=paused,quota_admission=quota_ledger.view(db,db.meta('account')),
                    interruption_retries=cfg.get('interruption_retries',3),endpoint_supported=guard.supported_endpoint(cfg),ready=guard.ready(db,cfg),
                    limit=limit,account=db.meta('account'),follow_platform=bool(cfg.get('follow_platform')),
                    auto_start=bool(cfg.get('auto_start')),ability_check=bool(cfg.get('ability_check')),
                    reasoning_effort=cfg.get('reasoning_effort','auto'),
                    degraded_reasoning_effort=cfg.get('degraded_reasoning_effort','auto'),
                    public_rules=db.meta('public_rules'),forecast=db.meta('forecast'),last_failure=db.meta('last_failure'),recent=recent,
                    account_sync=account_sync.handle(db.root,'read',{}),notices=notices.summary(db))
    if name=='notices':
        if 'acknowledged' in args and type(args['acknowledged']) is not bool:
            raise ValueError('invalid_arguments')
        for key in ('after','limit'):
            value=args.get(key)
            if value is not None and (type(value) is not int or value < 0 or (key=='limit' and not 1<=value<=200)):
                raise ValueError('invalid_arguments')
        return notices.list_notices(db,run=args.get('run'),task=args.get('task'),after=args.get('after'),
                                    limit=args.get('limit',50),acknowledged=args.get('acknowledged'),
                                    category=args.get('category'),kind=args.get('kind'),
                                    severity=args.get('severity'),state=args.get('state'))
    if name=='notices_ack':
        ids=args.get('ids')
        if (set(args)-{'ids','run'} or not isinstance(ids,list) or not 1<=len(ids)<=200
                or not all(isinstance(v,str) and 0<len(v)<=80 for v in ids)
                or ('run' in args and not isinstance(args['run'],str))):
            raise ValueError('invalid_arguments')
        return notices.ack(db,ids=ids,run=args.get('run'))
    if name=='account_refresh':
        return account_sync.handle(db.root,'refresh',args)
    if name=='stage':
        return bundles.stage(db.root,args)
    if name=='prepare':
        return route.prepare(db,args,config(),gateway.check_text,workspace.export)
    if name in ('submit','dispatch_plan'):
        cfg=config()
        if not cfg['enabled']:
            raise ValueError('dispatch_disabled')
        if not guard.ready(db,cfg):
            raise ValueError('relay_not_ready')
        fn=route.submit if name=='submit' else route.dispatch_plan
        return fn(db,args,cfg,gateway.check_text,workspace.export)
    if name=='reviews':
        if args.get('html'):
            return dict(summary=coordination.summary(db,args.get('run')),
                        html=coordination.review_page(db,args.get('run')))
        return dict(summary=coordination.summary(db,args.get('run')),
                    stages=coordination.list_stages(db,run=args.get('run'),
                        status=args.get('status'),limit=args.get('limit',50)))
    if name=='review_claim':
        return coordination.claim_stage(db,run=args.get('run'),stage_id=args.get('review'),
                                        owner=args.get('owner'), version=args.get('version')) or {'review':None}
    if name=='review_answer':
        return coordination.answer_stage(db,args['review'],args['version'],args['text'],owner=args.get('owner'))
    run=args['run']
    if name in ('wait_event', 'monitor'):
        from . import events, monitor
        seconds = args.get('seconds', 30)
        cursor = args.get('cursor')
        if (not isinstance(run, str) or not run or len(run) > 128 or type(seconds) is not int
                or not (0 if name == 'wait_event' else 1) <= seconds <= 40
                or ('cursor' in args and (not isinstance(cursor, str) or len(cursor) > 8192))):
            raise ValueError('invalid_arguments')
        if name == 'wait_event':
            return events.wait_event(db, run, cursor=cursor, seconds=seconds)
        return _monitor(db, run, cursor, seconds)
    current=status(db,run)
    if name=='answer':
        db.answer((run,args['name']),args['version'],args['text'],gateway.check_text,human=human)
        return status(db,run)
    if name=='cancel':
        db.cancel(run)
        return status(db,run)
    if name=='wait':
        end=time.monotonic()+min(40,max(0,args.get('seconds',30)))
        while time.monotonic()<end and not current.get('integration'):
            states={j['state'] for j in current['jobs']}
            if any(group.get('pending') or group.get('claimed')
                   for group in current['coordination']['stages'].values()):
                break
            if states.intersection({'waiting','paused'}) or (states.intersection(TERMINAL_WITHOUT_RESULT) and not states & {'running','queued'}):
                break
            time.sleep(.5)
            new=status(db,run)
            if new!=current:
                return new
    if name=='collect':
        if current.get('integration',{}).get('state')=='verified':
            guard.check(db,db.root/run/'combined.patch')
        for j in current['jobs']:
            path=db.root/run/j['name']/('s'+str(j['session']))/'result.json'
            if path.is_file():
                j['report']=str(path)
                j['verify_exit']=json.loads(path.read_text())['verify_exit']
            if j['state']=='done':
                j['patch']=str(guard.check(db,path.parent.parent/'result.patch'))
                session=db.ledger.session_for(run,j['name'],j['session'])
                if session and session['handoff_ref']:
                    j['handoff']=str(guard.check(db,path.parent/'HANDOFF.md'))
            elif j['state'] in ('stopped','handoff_ready','paused'):
                j['candidate']=str(guard.check(db,path.parent/'candidate.patch'))
                j['handoff']=str(guard.check(db,path.parent/'HANDOFF.md'))
    return current

def _monitor(db, run, cursor, seconds):
    from . import events, monitor
    from functools import partial
    if isinstance(cursor, str) and cursor.lstrip().startswith('{'):
        try:
            cursor = json.loads(cursor)
        except (ValueError, RecursionError):
            raise ValueError('invalid_arguments') from None
        if (not isinstance(cursor, dict) or not {'run','cursor','known'} <= set(cursor)
                <= {'run','cursor','known','notices'}):
            raise ValueError('invalid_arguments')
    return monitor.monitor(partial(events.wait_event, db), run, cursor=cursor, seconds=seconds)


def response(db,msg):
    if 'id' not in msg:
        return None
    dest={'jsonrpc':'2.0','id':msg['id']}
    method=msg.get('method')
    params=msg.get('params') or {}
    if method=='initialize':
        version=params.get('protocolVersion')
        if version not in ('2024-11-05','2025-03-26','2025-06-18','2025-11-25'):
            version='2025-06-18'
        dest['result']=dict(protocolVersion=version,capabilities={'tools':{'listChanged':False}},
                            serverInfo={'name':'codex-relay','version':'1.0.4'})
    elif method=='ping':
        dest['result']={}
    elif method=='tools/list':
        dest['result']={'tools':[dict(name=n,description=d,inputSchema=s) for n,(d,s) in COMMANDS.items()]}
    elif method=='tools/call':
        try:
            value=dispatch(db,params['name'],params.get('arguments',{}))
            encoded=json.dumps(value,ensure_ascii=False)
            error=False
        except Exception as exc:
            encoded=str(exc) if str(exc) in PUBLIC_ERRORS else 'request_rejected_or_unavailable'
            error=True
        dest['result']={'content':[{'type':'text','text':encoded}],'isError':error}
    else:
        dest['error']=dict(code=-32601,message='Method not found')
    return dest

def main():
    os.umask(0o077)
    if sys.argv[1:]==['daemon']:
        from .engine import daemon
        daemon()
        return
    db=Store()
    if sys.argv[1:2] == ['controller-usage'] and len(sys.argv) == 3:
        from . import controller_stats
        try:
            print(json.dumps(controller_stats.ingest(db, sys.argv[2], sys.stdin), ensure_ascii=False))
        except (TypeError, KeyError, ValueError, OverflowError):
            raise SystemExit('invalid_usage') from None
        return
    if sys.argv[1:]==['followup']:
        from . import followup
        try:
            result=followup.enqueue(db,config(),json.load(sys.stdin))
        except Exception as exc:
            raise SystemExit(str(exc) if str(exc) in PUBLIC_ERRORS else 'followup_rejected') from None
        print(json.dumps(result))
        return
    if sys.argv[1:2]==['check-resume'] and len(sys.argv)==3:
        from . import container
        try:
            result=container.check_resume(db,sys.argv[2],config())
        except Exception as exc:
            raise SystemExit(str(exc) if str(exc) in ('history_unavailable','reasoning_integrity')
                             else 'resume_check_failed') from None
        print(json.dumps(result))
        return
    if sys.argv[1:]==['mcp']:
        for line in sys.stdin:
            try:
                result=response(db,json.loads(line))
            except Exception:
                result=dict(jsonrpc='2.0',id=None,error=dict(code=-32600,message='Invalid request'))
            if result:
                print(json.dumps(result,ensure_ascii=False),flush=True)
        return
    if len(sys.argv)<2 or sys.argv[1] not in COMMANDS:
        raise SystemExit('codex-relay info | account_refresh | stage < files.json | dispatch_plan < plan.json | prepare < plan.json | submit < plan.json | '
                         'status|wait|cancel|collect RUN | monitor|wait_event RUN [SECONDS [CURSOR]] | controller-usage RUN | check-resume SESSION_ID | followup < feedback.json | '
                         'answer RUN TASK VERSION | reviews [RUN] | review_claim RUN | '
                         'review_answer REVIEW VERSION | notices [RUN] | notices_ack ID...')
    op=sys.argv[1]
    try:
        args={}
        if op in ('stage','prepare','submit','dispatch_plan'):
            args=json.load(sys.stdin)
        elif op in ('monitor', 'wait_event'):
            if not 3 <= len(sys.argv) <= 5:
                raise ValueError('invalid_arguments')
            run = sys.argv[2]
            seconds = int(sys.argv[3]) if len(sys.argv) >= 4 else (600 if op == 'monitor' else 30)
            cursor = sys.argv[4] if len(sys.argv) == 5 else None
            if not run or len(run) > 128 or (cursor is not None and len(cursor) > 8192):
                raise ValueError('invalid_arguments')
            if op == 'monitor':
                if not 1 <= seconds <= 1800:
                    raise ValueError('invalid_arguments')
                print(json.dumps(_monitor(db, run, cursor, seconds), ensure_ascii=False))
                return
            args.update(run=run, seconds=seconds)
            if cursor is not None:
                args['cursor'] = cursor
        elif op=='reviews':
            if len(sys.argv)>2:
                args['run']=sys.argv[2]
            if '--html' in sys.argv:
                args['html']=True
        elif op=='review_claim':
            if len(sys.argv)>2:
                args['run']=sys.argv[2]
        elif op=='review_answer':
            args.update(review=sys.argv[2],version=int(sys.argv[3]),
                        text=input('Main controller instruction: '))
        elif op=='notices':
            if len(sys.argv)>2:
                args['run']=sys.argv[2]
        elif op=='notices_ack':
            if len(sys.argv)>2:
                args['ids']=sys.argv[2:]
        elif op not in ('info','account_refresh'):
            args['run']=sys.argv[2]
        if op=='answer':
            if not sys.stdin.isatty():
                raise ValueError()
            args.update(name=sys.argv[3],version=int(sys.argv[4]),text=input('Your decision: '))
        print(json.dumps(dispatch(db,op,args,human=op=='answer'),ensure_ascii=False,indent=2))
    except Exception as exc:
        raise SystemExit(str(exc) if str(exc) in PUBLIC_ERRORS else 'request_rejected_or_unavailable')

if __name__=='__main__':
    main()
