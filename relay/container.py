"""Offline Docker runner. All JSON-RPC stays on stdin/stdout."""
import contextlib
import json
import os
from pathlib import Path
import queue
import shutil
import tempfile
import subprocess
import threading
import time
from . import allocation, coordination, gateway, diagnostics, retention
from .settings import resource_limits, RESOURCE_DEFAULTS
from .transport import Gate, serve

def name(key):
    return 'relay-'+key[0]+'-'+key[1].lower()

def _isolated_args(worker_name, cfg, *, temporary=True):
    limits = resource_limits(cfg)
    return ['docker','run','--pull=never',*(['--rm'] if temporary else ['--restart=no']),
          '-i','--name',worker_name,'--network','none',
          '--read-only','--user','65532:65532','--cap-drop=ALL','--security-opt=no-new-privileges',
          '--log-driver=none','--pids-limit='+str(limits['pids_limit']),
          '--memory='+str(limits['memory_mb'])+'m','--memory-swap='+str(limits['memory_mb'])+'m',
          '--cpus='+str(limits['cpu_limit']),'--ulimit','fsize=33554432:33554432','--tmpfs',
          '/tmp:rw,nosuid,nodev,size='+str(limits['tmp_mb'])+'m,mode=1777']

def flags(key,work,image,gate=None,cfg=None,*,retained=None):
    if ',' in str(work):
        raise ValueError('mount')
    pin=(cfg or {}).get('pin')
    if retained is not None:
        if not gate or not pin or ',' in str(retained['live']):
            raise ValueError('invalid_retention')
        base=_isolated_args(retained['name'],cfg,temporary=False)
        base+=['--label',retention.LABEL+'='+retained['session_id'],
               '--cidfile',str(retained['live'].parent/'container.id'),
               '--mount',f"type=bind,src={retained['live']},dst=/relay-state",
               '-e','RELAY_STATE_ROOT=/relay-state']
    else:
        base=_isolated_args(name(key),cfg)
    if gate and pin:
        if pin['runtime_image']!=image:
            raise ValueError('runtime_changed')
        base+=['--mount',f"type=bind,src={pin['codex_dir']},dst=/opt/codex,readonly",
               '--mount',f"type=bind,src={pin['bridge_path']},dst=/opt/relay/bridge.py,readonly",
               '-e','RELAY_MODEL='+cfg['model'],'-e','RELAY_CODEX_VERSION='+pin['codex_version']]
        if pin.get('vision_path'):
            base+=['--mount',f"type=bind,src={pin['vision_path']},dst=/opt/vision_mcp.py,readonly",
                   '--mount',f"type=bind,src={work.parent}/images,dst=/images",
                   '-e','RELAY_VISION_MCP=1']
    if gate:
        return base+['--mount',f'type=bind,src={work},dst=/work',
                     '--mount',f'type=bind,src={gate},dst=/gate,readonly',image]
    return base+["--mount",f"type=bind,src={work},dst=/work,readonly",'--entrypoint','/bin/sh',image]

def stop(key):
    subprocess.run(['docker','rm','-f',name(key)],stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL,timeout=20)


def check_resume(db, sid, cfg):
    """Local read check only. Do not claim a new pin or connect to a gateway."""
    from . import release
    status = retention.public_status(db.root, sid)
    if not status or not status['has_history']:
        raise ValueError('history_unavailable')
    session = db.ledger.session(sid)
    versions = release.ReleaseStore(db.root / 'releases')
    verified = versions.verify_run(session['run'])
    state = versions.state()
    version = verified['codex_version']
    record = state['releases'][version]
    package = versions.root / record['package']
    bridge = Path(verified['bridge_path'])
    if (record.get('source') != 'official-sigstore' or version in state['paused']
            or record['sha256'] != verified['codex_sha256']
            or release._package_files(package) != record['package_files']
            or release.sha256_file(bridge) != verified['bridge_sha256']):
        raise ValueError('pinned_release_invalid')
    path, data = retention.history(db.root, sid)
    from . import reasoning
    reasoning.restore(db, sid, session['thread_id'], cfg, data)
    requests = db.ledger.requests(sid)
    model = json.loads(requests[0]['meta']).get('model') if requests else None
    details = dict(version=version, model=model or cfg['model'],
                   thread=session['thread_id'], path=path.as_posix())
    probe = Path(__file__).resolve().parents[1] / 'deploy' / 'check_resume.py'
    cmd = _isolated_args('relay-check-' + os.urandom(12).hex(), cfg)
    cmd += ['--mount', f'type=bind,src={package},dst=/opt/codex,readonly',
            '--mount', f'type=bind,src={bridge},dst=/opt/relay/bridge.py,readonly',
            '--entrypoint', 'python3', record['runtime_image'], '-I', '-c', probe.read_text()]
    # Only stdin contains transcript data. The guest has its own hard timeout
    # as well, so a disconnected Docker client cannot keep the probe running.
    result = subprocess.run(cmd, input=json.dumps(details).encode() + b'\n' + data,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=55)
    if result.returncode or not result.stdout.strip().isdigit() or int(result.stdout) < 1:
        raise ValueError('resume_check_failed')
    return dict(same_thread=True, turns=int(result.stdout), expires_at=status['expires_at'])


def verification_copy(source,dest):
    shutil.copytree(source,dest)
    for path in [dest,*dest.rglob('*')]:
        if path.is_symlink():
            raise ValueError('invalid_candidate')
        path.chmod(0o755 if path.is_dir() or path.stat().st_mode & 0o111 else 0o644)

def clean_output(data):
    if len(data)>65536:
        return '[diagnostic omitted: too long]'
    try:
        text=gateway.redact_log(data.decode('utf-8'))
        gateway.check_text(text)
        return text[:3000]
    except (UnicodeDecodeError,gateway.Blocked):
        return '[diagnostic withheld]'

def verify(key,work,command,image,cfg=None):
    # Read-only guest mount is an independent copy in a host-private parent.
    with tempfile.TemporaryDirectory(dir=work.parent) as td:
        view=Path(td)/'view'
        verification_copy(work,view)
        timeout=resource_limits(cfg)['verify_seconds']
        verifier=(key[0]+'-verify',key[1]) if (cfg or {}).get('pin') else key
        cmd=flags(verifier,view,image,cfg=cfg)+['-ec','mkdir /tmp/test && cp -R /work/. /tmp/test/ && cd /tmp/test || exit 125\n'+command]
        with subprocess.Popen(cmd,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT) as proc:
            buf=bytearray()
            def drain():
                for part in iter(lambda: proc.stdout.read(8192),b''):
                    if len(buf)<=65536:
                        buf.extend(part)
            reader=threading.Thread(target=drain,daemon=True)
            reader.start()
            try:
                rc=proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                stop(verifier)
                proc.kill()
                rc=124
            reader.join(timeout=3)
            if rc:
                note=clean_output(bytes(buf)) if not reader.is_alive() else '[incomplete]'
                (work.parent/(key[1]+'.verification.log')).write_text(note)
            return rc

def pump(pipe,q):
    try:
        while True:
            line=pipe.readline(4*1024*1024)
            if not line or not line.endswith(b'\n'):
                break
            q.put(json.loads(line))
    except (ValueError,OSError):
        pass
    finally:
        q.put(None)

def user_input(text):
    return [{'type':'text','text':text,'text_elements':[]}]

_ACCEPTANCE = (
    "Cross-check the most error-prone requirement against an independent oracle or hand-computed "
    "examples. Test boundary and failure cases missing from the current suite. Add a focused "
    "regression in the allowed files for any uncovered behavior and fix discrepancies.",
    "Check the implementation with realistic combinations of inputs, deterministic stress or "
    "metamorphic tests as applicable. Investigate resource use, ordering and repeatability. "
    "Keep a minimal reproducible test for any failure and repair its cause.",
    "Review the public interface from the caller's perspective. Exercise the least-tested path "
    "in a fresh temporary workspace, including invalid input and recovery when relevant. "
    "Check the diff for regressions, correct uncovered defects and verify the final result.",
)


def extra_acceptance(db,key,gate,index):
    """Finite, useful same-thread work only. Never attribute a review to a human."""
    if index>=len(_ACCEPTANCE) or gate.warning or gate.stop or not getattr(gate,'ledger',None):
        return None
    session=db.ledger.session(gate.sid)
    count=allocation.programming_calls(session,db.ledger.requests(gate.sid))
    if count>=allocation.MIN_PROGRAMMING_CALLS:
        return None
    spec=json.loads(db.get(key)['spec'])
    prompt=("Relay automated acceptance follow-up. Continue the same task in /work and stay "
            "within the original write scope. " + _ACCEPTANCE[index] +
            " Run the approved verification command after changes: " + spec['verify'] +
            ". Do not repeat work already covered or split commands for counts. Give concrete "
            "commands, observations and any remaining gaps in DONE. Use HANDOFF at the budget warning.")
    gateway.check_text(prompt)
    db.ledger.add_event(gate.sid,'relay_input',actor='relay',outcome='acceptance',
                        summary='additional acceptance',meta={'index':index+1,'programming_calls':count})
    return prompt


def dialog(proc,db,key,cfg,gate,prompt,deadline,review=None,*,assign=None):
    gate.sid=db.ledger.current_session(*key)['session_id']
    resume=cfg.get('resume')
    restored_path=None
    recovering=bool(resume and resume.get('resume_assessment'))
    if recovering and assign is None:
        return 'blocked','invalid_assessment_recovery'
    checking=assign is not None and (not resume or recovering)
    dispatch_stage=None if checking else coordination.stage_for_session(db,gate.sid,'dispatch')
    followups=0
    pending_stage=None
    events=queue.Queue(maxsize=128)
    threading.Thread(target=pump,args=(proc.stdout,events),daemon=True).start()
    def send(method,params,number=None):
        msg=dict(method=method,params=params)
        if number is not None:
            msg['id']=number
        proc.stdin.write((json.dumps(msg)+'\n').encode())
        proc.stdin.flush()
    send('initialize',{'clientInfo':{'name':'codex_relay','title':'Relay','version':'1.0'}},1)
    tid=turn=last=None
    reviewed=False
    checkpoint=0
    tools=0
    while time.monotonic()<deadline:
        row=db.get(key)
        if row['state']=='cancelled':
            return 'cancelled',''
        thread_calls=row['calls']+(resume['calls'] if resume else 0)
        if (thread_calls>=60 and checkpoint<60) or (thread_calls>=75 and checkpoint<75):
            checkpoint=thread_calls
            db.meta('checkpoint:'+key[0]+':'+key[1],dict(session=row['session'],
                    calls=checkpoint,tokens=row['tokens'],tools=row['tools']))
            coordination.record_checkpoint(db,key,dict(calls=checkpoint,tokens=row['tokens'],
                                                       tools=row['tools']))
        if gate.stop and gate.stop!='budget_limit':
            return ('handoff' if gate.stop=='context_limit' else 'blocked'),gate.stop
        try:
            msg=events.get(timeout=.5)
        except queue.Empty:
            continue
        if msg is None:
            return 'blocked','client_closed'
        if 'error' in msg and gate.stop:
            if gate.stop in ('budget_limit','context_limit'):
                return 'handoff',gate.stop
            return 'blocked',gate.stop
        if 'error' in msg:
            return ('handoff','budget_limit') if gate.warning else ('blocked','client_error')
        mid=msg.get('id')
        method=msg.get('method')
        r=msg.get('result',{})
        p=msg.get('params',{})
        if tid and p.get('threadId',tid)!=tid:
            return 'blocked','wrong_thread'
        if method and mid is not None:
            return 'blocked','unexpected_client_request'
        if mid==1:
            if resume:
                from . import followup, resume_io
                try:
                    restored_path=followup.restore(db,gate.live,resume,gate)
                    params=resume_io.make_params(resume['thread_id'],cfg['model'])
                except (OSError, ValueError) as exc:
                    if str(exc) == 'reasoning_integrity':
                        return 'blocked','reasoning_integrity'
                    return 'blocked','history_unavailable'
            send('initialized',{})
            if resume:
                send('thread/resume',params,2)
            else:
                send('thread/start',{'modelProvider':'relay','model':cfg['model'],'cwd':'/work',
                                    'config':{'agents':{'enabled':False}},
                                    'ephemeral':False,'approvalPolicy':'never'},2)
        elif mid==2:
            if resume:
                from . import resume_io
                try:
                    resume_io.check_reply(r,resume['thread_id'],restored_path)
                except ValueError:
                    return 'blocked','wrong_thread'
            tid=r['thread']['id']
            if r['thread'].get('ephemeral') is True:
                return 'blocked','thread_not_persistent'
            if not diagnostics.safe_id(tid):
                return 'blocked','invalid_thread'
            db.ledger.update_session(gate.sid,thread_id=tid)
            gate.thread_id=tid
            db.ledger.add_event(gate.sid,'thread',outcome='resumed' if resume else 'started')
            if checking:
                from .assessment import QUESTION, RESUME_QUESTION
                gate.assessing=True
                question=RESUME_QUESTION if recovering else QUESTION
                send('turn/start',{'threadId':tid,'input':user_input(question)},3)
                continue
            if dispatch_stage:
                coordination.mark_sent(db,dispatch_stage['stage_id'],tid)
                pending_stage=dispatch_stage['stage_id']
            send('turn/start',{'threadId':tid,'input':user_input(prompt)},3)
        elif mid==3:
            turn=r['turn']['id']
            gate.turn_id=diagnostics.safe_id(turn)
        elif method=='item/started':
            if p['item']['type'] in ('commandExecution','fileChange','mcpToolCall'):
                db.ledger.add_event(gate.sid,'tool_call',summary=p['item']['type'],actor='child')
        elif method=='item/completed':
            item=p['item']
            if item['type']=='agentMessage':
                last=item['text'].strip()
                # The client can combine independently safe output fragments.
                # Check that final string too, before using it in a review/note.
                if getattr(gate, 'redactor', None):
                    last=gate.redactor.local_text(last)
                gateway.check_text(last)
            elif item['type'] in ('commandExecution','fileChange','mcpToolCall'):
                db.ledger.add_event(gate.sid,'tool_result',summary=item['type'],actor='child',
                    outcome=item.get('status') if item.get('status') in ('completed','failed') else 'unknown')
                tools+=1
                db.change(key,tools=tools)
        elif method=='turn/completed':
            if turn and p['turn'].get('id',turn)!=turn:
                return 'blocked','wrong_turn'
            if pending_stage and p['turn']['status']=='completed':
                coordination.mark_delivered(db,pending_stage)
                pending_stage=None
            if gate.stop and gate.stop not in ('budget_limit','context_limit'):
                return 'blocked',gate.stop
            if gate.stop in ('budget_limit','context_limit'):
                # The final allowed reply has already been delivered. Preserve
                # its summary, but never treat an incomplete turn as success.
                if p['turn']['status']=='completed' and last and tools:
                    if last.startswith('HANDOFF'):
                        return 'handoff',last
                    if last.startswith('DONE') and (reviewed or review is None):
                        return 'done',last[:2500]
                return 'handoff','budget_limit'
            if checking and p['turn']['status']=='completed' and row['calls']:
                from .assessment import classify
                attempted=tools+int(getattr(gate,'assessment_tool_attempt',False))
                grade=classify(last or '',tool_calls=attempted)
                started=time.monotonic()
                key,prompt,effort,dispatch_stage=assign(grade)
                deadline+=time.monotonic()-started
                if db.get(key)['state']!='running':
                    return 'cancelled',''
                gate.key=key
                gate.reasoning_effort=effort
                gate.assessing=checking=False
                gate.turn_id=turn=last=None
                pending_stage=dispatch_stage['stage_id']
                coordination.mark_sent(db,pending_stage,tid)
                send('turn/start',{'threadId':tid,'input':user_input(prompt)},3)
                continue
            if p['turn']['status']!='completed' or not last or not row['calls']:
                return 'blocked','incomplete_turn'
            if last.startswith('DONE') and tools and (reviewed or review is None):
                follow=extra_acceptance(db,key,gate,followups)
                if follow:
                    followups+=1
                    send('turn/start',{'threadId':tid,'input':user_input(follow)},3)
                    gate.turn_id=turn=last=None
                    continue
                # A terse child may finish all three checks with few tool calls.
                # Ask the controller to inspect the new evidence in this thread,
                # never recycle a template or exceed the safety budget.
                if (review is None or gate.warning or followups<len(_ACCEPTANCE)
                        or allocation.programming_calls(db.ledger.session(gate.sid),
                            db.ledger.requests(gate.sid))>=allocation.MIN_PROGRAMMING_CALLS):
                    return 'done',last[:2500]
            if last.startswith('QUESTION ') and not gate.warning:
                question=last[9:][:1400]
                if not db.change(key,('running',),state='waiting',question=question):
                    return 'cancelled',''
                while time.monotonic()<deadline:
                    row=db.get(key)
                    if row['state']=='cancelled':
                        return 'cancelled',''
                    if row['answer']:
                        db.change(key,answer=None)
                        send('turn/start',{'threadId':tid,'input':user_input(row['answer'])},3)
                        turn=last=None
                        break
                    time.sleep(1)
            elif last.startswith('HANDOFF') or (gate.warning and not last.startswith('DONE')):
                return 'handoff',last
            elif (last.startswith('REPORT') or (last.startswith('DONE') and (not reviewed or tools))) and review is not None:
                started=time.monotonic()
                verdict=review(last.partition(' ')[2].strip()[:2500])
                reviewed=True
                deadline+=time.monotonic()-started
                if not isinstance(verdict,dict):
                    return 'blocked','review_unavailable'
                if verdict.get('cancelled'):
                    return 'cancelled',''
                if verdict.get('blocked'):
                    return 'blocked',verdict['blocked']
                if not verdict.get('text'):
                    return 'blocked','review_unavailable'
                if db.get(key)['state']!='running' or gate.stop or gate.warning:
                    return 'blocked','review_window_closed'
                if verdict.get('stage_id'):
                    pending_stage=verdict['stage_id']
                    coordination.mark_sent(db,pending_stage,tid)
                send('turn/start',{'threadId':tid,'input':user_input(verdict['text'])},3)
                turn=last=None
            else:
                return 'blocked','missing_completion_or_tools'
    return 'blocked','session_timeout'

@contextlib.contextmanager
def vision_socket(db,key,cfg,work,gate_dir,gate):
    if not cfg.get('pin',{}).get('vision_path'):
        yield
        return
    from . import guard,vision
    images=work.parent/'images'
    images.mkdir(mode=0o700)
    os.chown(images,65532,65532)
    ctx=vision.SessionContext(gate.sid,images,*key)
    service=vision.VisionService(db.root/'vision',store=db,
        is_session_active=lambda c: not gate.stop and db.get(key)['state']=='running',
        is_authorized=lambda c,ids: guard.live(db,key,cfg,vision=True))
    try:
        from .media import images as registered_images
        for src in registered_images(db.root,cfg['authorization']['consent_id'],key[1]):
            service.register_image(vision.SessionContext(gate.sid,src.parent,*key),src.name)
        with vision.serve_socket(gate_dir/'vision.sock',service,ctx):
            yield
    finally:
        shutil.rmtree(images,ignore_errors=True)
        shutil.rmtree(service.attachments.root/gate.sid,ignore_errors=True)

def run(db,key,cfg,secret,work,gate_dir,prompt,review=None,*,assign=None):
    gate=Gate(db,key,cfg,secret)
    # Change ownership only on the new sanitized copy, never on the source.
    for path in [work,*work.rglob('*')]:
        if path.is_symlink():
            raise ValueError('unsafe_link')
        os.chown(path,65532,65532,follow_symlinks=False)
    # Linux Unix socket names are bounded, regardless of the task name length.
    with contextlib.ExitStack() as stack:
        if len(os.fsencode(gate_dir))>90:
            folder=stack.enter_context(tempfile.TemporaryDirectory(dir=db.root))
            gate_dir=Path(folder)/'g'
        stack.enter_context(serve(gate_dir,gate))
        stack.enter_context(vision_socket(db,key,cfg,work,gate_dir,gate))
        retained=None
        if cfg.get('pin') and gate.sid:
            retained=retention.register(db,gate.sid)
            gate.live=retained['live']
            stack.callback(retention.close_worker,db,gate.sid)
        worker_name=retained['name'] if retained else name(key)
        proc=subprocess.Popen(flags(key,work,cfg['image'],gate_dir,cfg,retained=retained),stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
        def review_paused(text):
            # The guest cannot mutate files while the host reads a review snapshot.
            subprocess.run(['docker','pause',worker_name],check=True,timeout=20,stdout=subprocess.DEVNULL)
            try:
                return review(text)
            finally:
                subprocess.run(['docker','unpause',worker_name],check=True,timeout=20,stdout=subprocess.DEVNULL)
        result=None
        try:
            result=dialog(proc,db,key,cfg,gate,prompt,time.monotonic()+cfg['session_seconds'],
                          review=review_paused if review and cfg.get('auto_review',True) else None,
                          assign=assign)
        finally:
            # app-server listens on stdio. EOF lets it flush and exit after
            # turn/completed. Force cleanup only for errors or a hung client.
            finished=result and (result[0]=='done' or
                                 (result[0]=='handoff' and result[1].startswith('HANDOFF')))
            forced=False
            # A rejected response is a closed local transport, too. Let the
            # client flush and exit on EOF; never issue another model call.
            interrupted=(result and (getattr(gate,'stop',None) or
                         (result[0]=='blocked' and
                          (result[1].startswith('transport_') or result[1]=='timeout'))))
            if (finished or interrupted) and proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.stdin.close()
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    pass
            if proc.poll() is None:
                forced=True
                if retained:
                    with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
                        retention.interrupt(db,gate.sid)
                else:
                    stop(key)
            try:
                code=proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                forced=True
                proc.kill()
                code=proc.wait()
            if getattr(proc,'stdin',None):
                with contextlib.suppress(OSError):
                    proc.stdin.close()
            proc.stdout.close()
            if db and gate.sid:
                db.ledger.add_event(gate.sid,'thread',outcome='forced' if forced else 'exited',
                                    meta={'exit':code})
        if finished and (forced or code!=0):
            return 'blocked','client_shutdown_failed'
        return result
