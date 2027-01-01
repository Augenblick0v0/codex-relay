"""Per-session Unix transport. Nothing listens on a host TCP port."""
from collections import Counter
import contextlib
import hashlib
import http.client
import http.server
import json
import os
import re
import socketserver
import ssl
import threading
import time
from . import diagnostics
from . import gateway, endpoint, settings
from . import isolation, reasoning
from .redaction import Redactor
from urllib.parse import urlsplit

MAX_REQUEST = 32*1024*1024
MAX_RESPONSE = 16*1024*1024


def signals(calls, assistants, tokens, cfg, header=None):
    reasons=[]
    if calls>=min(75,cfg['handoff_at']): reasons.append('calls')
    if calls>=78: reasons.append('urgent')
    if assistants>=75: reasons.append('assistants')
    if tokens>=min(180000,cfg['warn_tokens']): reasons.append('input')
    if header in ('warn','rotate_required'): reasons.append(header)
    return reasons


def handoff_header(value):
    if value is None: return None
    if isinstance(value,str) and value.strip().lower() in ('warn','rotate_required','ok','normal'):
        return value.strip().lower()
    return 'unknown'

API_TIMEOUT_DEFAULT = settings.DEFAULTS['api_timeout']
PIRTEN_HOST = 'api.pirten.com'
def proxy_address():
    """Opt-in loopback tunnel for the Pirten text transport only."""
    port=os.environ.get('CODEX_RELAY_PROXY_PORT')
    if port is None:
        return None
    if not re.fullmatch('[1-9][0-9]{0,4}',port) or int(port)>65535:
        raise ValueError('invalid_proxy_port')
    return ('127.0.0.1',int(port))

def context_blocks(request):
    """Fingerprint the validated envelope and each input item, never retaining text.

    Cumulative digests let a growing message reuse only its unchanged prefix.
    Keep multiplicities so repeating a previous item still costs new input.
    """
    blocks=Counter()
    def add(value):
        data=json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()+b','
        prefix=hashlib.sha256()
        for offset in range(0,len(data),1024):
            part=data[offset:offset+1024]
            prefix.update(part)
            blocks[prefix.digest(),len(part)]+=1
    add(dict(request,input=[]))
    for item in request['input']:
        add(item)
    return blocks

def client_metadata(headers, pin, thread_id):
    """Keep the actual app-server identity. Never copy arbitrary guest headers."""
    if headers is None or not pin:
        return {}
    def single(name):
        values=headers.get_all(name,[])
        return values[0] if len(values)==1 else ''
    origin=single('Originator')
    agent=single('User-Agent')
    match=re.fullmatch(r'codex_relay/([0-9]+\.[0-9]+\.[0-9]+) '
                       r'\(Debian [0-9.]{1,16}; (?:x86_64|aarch64)\) dumb \(codex_relay; 1\.0\)',agent)
    if origin!='codex_relay' or not match or match[1]!=pin.get('codex_version'):
        return {}
    result={'User-Agent':agent,'Originator':origin}
    if thread_id and re.fullmatch(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}',thread_id):
        for name in ('Session-Id','Thread-Id','X-Client-Request-Id'):
            value=single(name)
            if value==thread_id:
                result[name]=value
    return result

def _error_kind(exc):
    # Exception messages can include response bytes, URLs, and credentials.
    for typ,label in (
        (ssl.SSLCertVerificationError,'certificate'),
        ((ssl.SSLEOFError,ssl.SSLZeroReturnError),'tls_eof'),(ssl.SSLError,'tls'),
        (http.client.RemoteDisconnected,'remote_closed'),
        (http.client.IncompleteRead,'incomplete_read'),
        (http.client.BadStatusLine,'invalid_status'),
        (http.client.HTTPException,'http_protocol'),
        (TimeoutError,'timeout'),(ConnectionResetError,'reset'),
        (BrokenPipeError,'broken_pipe'),(ConnectionRefusedError,'refused'),
        (OSError,'io'),(ValueError,'invalid_value')):
        if isinstance(exc,typ):
            return label
    return 'unexpected'


def _connect(host,port,addresses,timeout,meta):
    """A fresh TLS handshake may be retried only before any HTTP write."""
    started=time.monotonic()
    meta['transport_phase']='connect'
    proxy=proxy_address() if isinstance(host,str) and host.lower()==PIRTEN_HOST else None
    route='proxy' if proxy else 'direct'
    meta['route']=route
    for attempt in (1,2):
        meta['connect_attempts']=attempt
        conn=endpoint.PinnedHTTPSConnection(host,port,addresses,timeout)
        if proxy:
            conn.proxy_address=proxy
        try:
            conn.connect()
            # Do not let http.client implicitly reconnect inside request().
            conn.auto_open=False
            meta['connect_ms']=round(1000*(time.monotonic()-started))
            return conn
        except Exception as exc:
            with contextlib.suppress(OSError):
                conn.close()
            if (attempt==2 or not isinstance(exc,OSError) or
                    (isinstance(exc,ssl.SSLError) and _error_kind(exc)!='tls_eof') or
                    time.monotonic()-started>=timeout):
                raise
            meta['first_connect_error']=_error_kind(exc)


def upstream(payload, secret, base_url=endpoint.DEFAULT_BASE_URL, timeout=API_TIMEOUT_DEFAULT, trace=None):
    url=endpoint.request_url(base_url)
    parts=urlsplit(url)
    host=parts.hostname
    if host is None:
        raise ValueError('地址主机无效')
    port=parts.port or 443
    meta=trace.meta if trace is not None else {}
    meta['transport_phase']='resolve'
    addresses=endpoint.resolve_public(host,port)
    conn=_connect(host,port,addresses,timeout,meta)
    try:
        headers=dict(trace.client_headers) if trace is not None else {}
        headers.update({"Content-Type":"application/json","Accept":"text/event-stream",
                        "Authorization":"Bearer "+secret})
        if trace is not None:
            meta['transport_phase']='authorize'
            trace.before_send()
        meta['transport_phase']='write'
        start=time.monotonic()
        conn.request("POST",parts.path,payload,headers)
        meta.update(transport_phase='headers',write_ms=round(1000*(time.monotonic()-start)))
        start=time.monotonic()
        r=conn.getresponse()
        meta.update(transport_phase='body',headers_ms=round(1000*(time.monotonic()-start)))
        if trace is not None:
            trace.status=r.status
            header=handoff_header(r.getheader('X-Pirten-Handoff-Status'))
            if header and header not in ('ok','normal'):
                meta['handoff_status']=header
            trace.up_id=diagnostics.safe_id(r.getheader("x-request-id"))
            trace.retry_after=r.getheader("Retry-After")
            trace.challenge=r.getheader("cf-mitigated")=="challenge"
        if r.status!=200:
            # Receiving a denial is conclusive even when its body gets truncated.
            try:
                data=r.read(8192) if trace is not None else b""
            except (OSError,http.client.HTTPException):
                trace.error_read_failed=True
                data=b""
            return r.status,"",data
        if r.getheader("Content-Encoding","identity")!="identity":
            raise ValueError('content_encoding')
        typ=r.getheader("Content-Type","").split(';')[0].strip().lower()
        try:
            data=r.read(MAX_RESPONSE+1)
        except http.client.IncompleteRead as exc:
            # A dropped HTTP chunk terminator after the complete SSE stream
            # must not lose a valid reply. Still verify the *entire* buffer,
            # including response.completed, usage, and all privacy checks.
            data=exc.partial
            meta['partial_bytes']=len(data)
            if (typ!='text/event-stream' or r.chunked is not True or
                    not re.search(rb'(?:^|\n)data: ?\[DONE\]\r?\n\r?\n\Z',data)):
                raise
            meta['missing_chunk_terminator']=True
        if len(data)>MAX_RESPONSE:
            raise ValueError('size_limit')
        return 200,typ,data
    finally:
        with contextlib.suppress(OSError):
            conn.close()

class Gate:
    def __init__(self,store,key,cfg,secret,send=None):
        self.store,self.key,self.cfg,self.secret,self.send=store,key,cfg,secret,send
        self.api_timeout=settings.check_integer('api_timeout',cfg.get('api_timeout',API_TIMEOUT_DEFAULT))
        self.max_output_tokens=settings.check_integer('max_output_tokens',cfg.get('max_output_tokens',0))
        self.assessing=False
        self.assessment_tool_attempt=False
        self.reasoning_effort=cfg.get('reasoning_effort','auto')
        if self.reasoning_effort not in settings.EFFORTS:
            raise ValueError('reasoning_effort 配置无效')
        self.api_base_url=endpoint.normalize_base_url(cfg.get('api_base_url',endpoint.DEFAULT_BASE_URL))
        self.session=store.get(key)['session']
        self.lock=threading.Lock()
        self.warning=False
        self.stop=None
        self.last=0
        self.last_blocks=None
        self.ledger=getattr(store,'ledger',None)
        self.sid=self.ledger.current_session(*key)['session_id'] if self.ledger else None
        self.thread_id=self.turn_id=None
        self.status=self.issue=None
        self.redactor=Redactor(execution=True, pirten=self.api_base_url == endpoint.DEFAULT_BASE_URL)
        self.reference_thread=None
        self.client_headers={}
        self.attempt=None

    def integrity_failure(self, stage):
        # A mismatched sequence proves a fault, not how many items were lost.
        self.meta['reasoning_integrity']=dict(state='damaged')
        self.issue=dict(stage=stage,code=reasoning.ERROR,evidence=reasoning.ERROR,
                        confidence='local',message=reasoning.MESSAGE,action=reasoning.ACTION,
                        meta=dict(scope='task'))
        return self.fail(reasoning.ERROR)

    def before_send(self):
        if self.cfg.get('resume'):
            expected=self.cfg['resume']['thread_id']
            if (self.thread_id!=expected or self.client_headers.get('Thread-Id')!=expected
                    or self.client_headers.get('Session-Id')!=expected):
                raise ValueError('wrong_thread')
        if self.cfg.get('pin'):
            from . import guard
            guard.live(self.store,self.key,self.cfg)
        if self.ledger:
            if self.store.get(self.key)['state']!='running':
                raise ValueError('cancelled')
            self.ledger.mark_request(self.attempt,sent=1,meta=self.meta)
            self.ledger.add_event(self.sid,'request_sent',request_id=self.attempt,outcome='sending')
        self.sent=True


    def fail(self,code):
        self.stop=code
        if self.status==403 and self.issue:
            return 403,'application/json',json.dumps({'error':{'type':'permission_error',
                'code':self.issue['code'],'message':self.issue['message']}}).encode()
        return 400,'application/json',json.dumps({'error':{'message':code,'type':'invalid_request_error'}}).encode()

    def request(self,body,headers=None):
        with self.lock:
            if self.stop:
                return self.fail(self.stop)
            self.attempt=None
            self.sent=False
            self.challenge=False
            self.error_read_failed=False
            self.client_headers=client_metadata(headers,self.cfg.get('pin'),self.thread_id)
            self.usage=self.issue=self.status=self.up_id=self.retry_after=None
            self.meta=dict(provider='text',model=self.cfg['model'],request_bytes=len(body),
                           phase='assessment' if self.assessing else 'programming',
                           effort=self.reasoning_effort,client_header_count=len(self.client_headers))
            self.redactor.begin(self.meta)
            if self.ledger:
                self.attempt=self.ledger.begin_request(self.sid,turn_id=self.turn_id,meta=self.meta)
            result=self._request(body)
            if self.ledger:
                self._record(result[0])
            return result

    def oversize(self,size):
        with self.lock:
            if self.stop:
                return
            self.stop='request_too_large'
            if self.ledger:
                rid=self.ledger.begin_request(self.sid,meta={'request_bytes':size,'sent_body_bytes':0})
                self.ledger.finish_request(rid,terminal='error',sent=0,delivered=0,local_status=400)
                self.ledger.record_error(self.sid,rid,stage='preflight',code=self.stop,confidence='local')

    def _record(self,local):
        rid=self.attempt
        usage=self.usage
        values=None
        if usage is not None:
            values={**usage,**getattr(usage,'details',{})}
        elif not self.sent:
            values=dict(input_tokens=0,output_tokens=0,total_tokens=0,source='local')
        if not self.sent:
            self.meta['estimated_micros']=0
        elif usage is not None:
            from .quota import estimate_cost
            self.meta['estimated_micros']=estimate_cost(values,self.meta.get('price')).get('amount_micros')
        terminal='complete' if local==200 else ('timeout' if self.stop=='timeout' else 'error')
        self.ledger.finish_request(rid,terminal=terminal,usage=values,local_status=local,
            delivered=0,has_output=int(getattr(usage,'has_output',False)),
            upstream_status=self.status,upstream_request_id=self.up_id,
            response_id=diagnostics.safe_id(getattr(usage,'response_id',None)),meta=self.meta)
        from . import notices
        first=self.meta.get('first_connect_error')
        if first:
            notices.emit(self.store,kind='fault',run=self.key[0],task=self.key[1],request_id=rid,
                         session_id=self.sid,stage='connect',code='connect_'+first,
                         message='首个连接失败，尚未发送时重连',retries=1,retry_limit=1)
        if self.meta.get('handoff_reasons') or self.meta.get('handoff_status'):
            reason=self.meta.get('handoff_status') or self.meta['handoff_reasons'][0]
            if not getattr(self,'_reported_handoff',None)==reason:
                self._reported_handoff=reason
                notices.emit(self.store,kind='note',run=self.key[0],task=self.key[1],request_id=rid,
                             session_id=self.sid,stage='handoff',code=reason,
                             message='交接信号 '+reason+'，待返回工具 '+str(self.meta.get('pending_tools',0)))
        if local==200:
            self.ledger.add_event(self.sid,'model_reply',request_id=rid,outcome='verified')
            return
        info=self.issue or dict(stage='response' if self.sent else 'preflight',
            code=self.stop,message=self.stop,confidence='local',
            action='复核用量和任务状态，禁止自动重放' if self.sent else '检查本地授权、参数和预算')
        error=self.ledger.record_error(self.sid,rid,**info)
        self.ledger.mark_request(rid,error_id=error)
        from .recovery import HTTP
        if self.status in HTTP:
            # Respect a temporary provider backoff without a permanent global hold.
            after=info['meta'].get('retry_after')
            if after:
                self.store.meta('retry_after:'+self.sid,int(time.time())+after)
        elif self.issue and info['meta']['scope']!='task':
            delay=max(info['meta']['retry_after'] or 0,self.cfg.get('cooldown_seconds',300))
            scope=info['meta']['scope']
            self.store.meta('hold:'+self.api_base_url,dict(scope=scope,code=info['code'],
                error_id=error,review_after=int(time.time())+delay))

    def _request(self,body):
        try:
            if len(body)>MAX_REQUEST:
                return self.fail('request_too_large')
            if self.redactor.references and self.thread_id != self.reference_thread:
                return self.integrity_failure('preflight')
            body=isolation.prepare(self,body)
            payload=gateway.prepare(body,redactor=self.redactor)
            spellings={}
            request=gateway._loads_strict(payload.decode(),spellings=spellings)
            if request['model']!=self.cfg['model'] or request.get('previous_response_id') or request.get('store',False):
                return self.fail('request_policy')
            if any(t.get('type') in ('web_search','web_search_preview') for t in request.get('tools',[])):
                return self.fail('external_tools_disabled')
            prior=(self.cfg.get('resume') or {}).get('calls',0)
            used=self.store.get(self.key)['calls']
            assistants=sum(i.get('role')=='assistant' and i.get('type')=='message' for i in request['input'])
            self.meta.update(history_assistants=assistants,thread_calls=prior+used+1,
                             history_assistants_estimated=True)
            if assistants>=100 or prior+used>=80:
                return self.fail('budget_limit')
            if assistants>=75 or prior+used+1>=75:
                self.warning=True
            changed=False
            if (self.redactor.pirten and (request.get('reasoning') or self.redactor.references
                    or self.reasoning_effort != 'auto') and not request.get('include')):
                request['include']=['reasoning.encrypted_content']
                changed=True
            if self.assessing:
                # Keep the official grouped preamble intact. The gateway has
                # already restricted it to local tools, and no_tools below
                # prevents even an ignored tool_choice from reaching Codex.
                grouped=request['input'][0].get('type')=='additional_tools'
                self.meta['assessment_format']='grouped' if grouped else 'legacy'
                request['tool_choice']='none'
                if not grouped:
                    request['tools']=[]
                    request.pop('parallel_tool_calls',None)
                changed=True
            if self.max_output_tokens:
                current=request.get('max_output_tokens')
                if current is None or current>self.max_output_tokens:
                    request['max_output_tokens']=self.max_output_tokens
                    changed=True
            if self.reasoning_effort!='auto':
                options=request.get('reasoning')
                if options is None:
                    options={}
                if not isinstance(options,dict):
                    raise ValueError('reasoning 配置无效')
                options['effort']=self.reasoning_effort
                request['reasoning']=options
                changed=True
            # A turn/steer can arrive after the next request has left, or
            # interrupt an in-flight tool. Attach the host notice only to the
            # next actual request. Never synthesize a user turn or another call.
            if self.warning:
                used=self.store.get(self.key)['calls']
                remaining=self.cfg['stop_at']-used
                final=(remaining<=1 or self.last>=self.cfg['warn_tokens'] or
                       used<self.cfg['handoff_at'])
                if final:
                    lead='No more tools. Reply HANDOFF now. '
                    request['tool_choice']='none'
                else:
                    lead=('Wrap up now. Only if needed, run a single short final check before '
                          'your HANDOFF. No more edits. Otherwise reply HANDOFF now. ')
                notice=('Relay automatic budget warning. '+lead+
                        'Start the final answer with HANDOFF alone on the first line. Then write '
                        'all five sections with these exact plain text labels on separate lines '
                        'in this order, followed by the content in the task language:\n'
                        'GOAL: one sentence stating the goal and acceptance criteria\n'
                        'CHANGES: exact files, important symbols and changes\n'
                        'CHECKS: actual commands, outcomes, failures and error excerpts\n'
                        'NEXT: unfinished work and the first 1-3 concrete steps\n'
                        'BOUNDARIES: constraints and approaches already ruled out. '
                        'The host writes HANDOFF.md. Do not create it yourself.')
                request['input'].append(dict(type='message',role='developer',content=[
                    dict(type='input_text',text=notice)]))
                self.meta['final_notice']=final
                self.meta['budget_notice']=True
                changed=True
            if changed:
                payload=gateway._json_dumps(request,spellings).encode()
                if self.warning or self.assessing:
                    payload=gateway.prepare(payload,redactor=self.redactor)
            if len(payload)>MAX_REQUEST:
                return self.fail('request_too_large')
            gateway.recheck(payload,self.redactor)
            isolation.verify_history(self,request)
            self.meta['wire_effort']=(request.get('reasoning') or {}).get('effort')
            self.meta['sent_body_bytes']=len(payload)
            # The wire format repeats tools, history and opaque reasoning on every
            # call. Reuse the verified cost of unchanged input for context only.
            blocks=context_blocks(request)
            ceiling=max(len(payload),self.last)
            # Formatting whitespace and JSON escapes do not consume model
            # context. Only the validated, canonical content contributes.
            canonical=sum(length*count for (_,length),count in blocks.items())
            size=min(ceiling,max(canonical,self.last))
            method='byte_upper_bound'
            if self.last_blocks is not None:
                added=blocks-self.last_blocks
                delta=sum(length*count for (_,length),count in added.items())
                size=min(size,self.last+delta)
                method='verified_input_plus_delta'
                self.meta.update(previous_input=self.last,new_input_bytes=delta)
            self.meta.update(estimated_input=size,estimate=method,budget_input_upper_bound=ceiling,
                             max_output=request.get('max_output_tokens'))
            if size>=min(200000,self.cfg['stop_tokens']):
                return self.fail('context_limit')
            if size>=min(180000,self.cfg['warn_tokens']):
                self.warning=True
            if self.cfg.get('pin'):
                from . import guard
                try:
                    self.meta['attempt_id']=self.attempt
                    guard.budget(self.store,self.key,self.meta,guard.policy())
                except ValueError:
                    return self.fail('task_budget_unavailable')
            calls=self.store.reserve(self.key,self.session,self.cfg['stop_at'])
        except gateway.Blocked as exc:
            self.meta['block_rule']=exc.code
            if exc.code == reasoning.ERROR:
                return self.integrity_failure('preflight')
            return self.fail('request_blocked')
        except ValueError:
            return self.fail('budget_or_protocol')
        except Exception:
            return self.fail('gate_unavailable')
        try:
            if self.send is None:
                code,typ,data=upstream(payload,self.secret,base_url=self.api_base_url,timeout=self.api_timeout,trace=self)
            else:
                self.before_send()
                code,typ,data=self.send(payload,self.secret)
            self.status=code
            self.meta['transport_phase']='verify'
            if code!=200:
                self.issue=diagnostics.classify(code,data,self.retry_after,challenge=self.challenge)
                if self.error_read_failed and self.issue['confidence']=='status':
                    self.issue['evidence']='body_read_failed'
                return self.fail('rate_limited' if code==429 else 'upstream_error')
            if typ not in ('text/event-stream','application/json') or len(data)>MAX_RESPONSE:
                return self.fail('unsupported_response')
            self.meta.update(response_type=typ, response_bytes=len(data))
            usage=(gateway.finish(data,typ,self.redactor,no_tools=True) if self.assessing
                   else gateway.finish(data,typ,self.redactor))
            if getattr(usage,'reported_effort',None):
                self.meta['reported_effort']=usage.reported_effort
            if self.assessing and getattr(usage,'tool_rejected',False):
                self.assessment_tool_attempt=True
                self.meta['tool_rejected']=True
            self.usage=usage
            if (self.redactor.pirten and 'reasoning.encrypted_content' in request.get('include', [])
                    and getattr(usage, 'details', {}).get('reasoning_tokens', 0) > 0
                    and not self.meta.get('reasoning_integrity', {}).get('items')):
                return self.integrity_failure('response')
            if getattr(usage,'delivery',None) is not None:
                typ,data='text/event-stream',usage.delivery
                usage.delivery=None
                self.meta['response_adjustments']=usage.adjustments
                if len(data)>MAX_RESPONSE:
                    raise gateway.Blocked('too_large')
            tokens=usage['input_tokens']
            if type(tokens) is not int or tokens<=0 or usage['total_tokens']<=0:
                return self.fail('usage_unknown')
            self.redactor.verified()
            self.reference_thread=self.thread_id
            reasoning.checkpoint(self)
            isolation.committed(self,usage)
            self.last=tokens
            self.last_blocks=blocks
            if not self.store.change(self.key,('running',),tokens=tokens):
                return self.fail('cancelled')
            header=self.meta.get('handoff_status')
            triggers=signals(prior+calls,assistants,max(size,tokens),self.cfg,header)
            if calls>=self.cfg['handoff_at'] and 'calls' not in triggers:
                triggers.append('calls')
            self.meta['handoff_reasons']=triggers
            self.meta['pending_tools']=len(getattr(usage,'issued_calls',[]))
            self.warning |= bool(triggers)
            if (header=='rotate_required' or calls>=self.cfg['stop_at'] or prior+calls>=80
                    or tokens>=min(200000,self.cfg['stop_tokens'])):
                self.stop='budget_limit'
            return 200,typ,data
        except gateway.Blocked as exc:
            if exc.code == reasoning.ERROR:
                return self.integrity_failure('response')
            self.issue=diagnostics.response_rejection(exc.code)
            if exc.code=='sensitive_tool_arguments' and self.meta.get('tool_argument_rules'):
                self.issue['evidence'] += '/' + self.meta['tool_argument_rules'][0]
            return self.fail(self.issue['code'])
        except Exception as exc:
            phase=self.meta.get('transport_phase','provider')
            kind=_error_kind(exc)
            self.meta.update(transport_phase=phase,transport_error=kind)
            code='timeout' if kind=='timeout' else 'transport_'+phase+'_failed'
            action=('上游结果待核实，禁止重放' if self.sent else '未开始发送 HTTP 请求，检查连接和授权')
            self.issue=dict(stage='response' if self.sent else 'preflight',code=code,
                evidence=phase+'/'+kind,confidence='local',message='传输阶段 '+phase+' · '+kind,
                action=action,meta=dict(scope='task'))
            return self.fail(code)


# Older pinned, isolated clients close an idle bridge after 300 seconds.
# A local informational status keeps that socket active during full-response
# validation. It carries no body and never goes to the model endpoint.
PROCESSING_INTERVAL = 90

@contextlib.contextmanager
def _processing(handler, gate):
    if handler.request_version != 'HTTP/1.1' or not getattr(gate, 'cfg', {}).get('pin'):
        yield
        return
    finished = threading.Event()

    def notify():
        while not finished.wait(PROCESSING_INTERVAL):
            try:
                handler.wfile.write(b'HTTP/1.1 102 Processing\r\n\r\n')
            except OSError:
                # The actual attempt is still in flight. Its state and usage
                # must be recorded before handling the lost client connection.
                return

    thread = threading.Thread(target=notify, daemon=True)
    thread.start()
    try:
        yield
    finally:
        finished.set()
        thread.join()  # No interim write can race the final response.


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self,*args):
        return
    def do_POST(self):
        if (self.path != '/v1/responses' or self.headers.get('Transfer-Encoding') or
            self.headers.get('Content-Encoding') or self.headers.get('Cookie') or
            self.headers.get('Authorization') or self.headers.get_content_type()!='application/json' or
            len(self.headers.get_all('Content-Length',[]))!=1):
            self.send_error(400)
            return
        try:
            value=self.headers['Content-Length']
            if not re.fullmatch(r'[0-9]+',value) or int(value)==0:
                raise ValueError()
            # Never reserve memory for bytes the client hasn't actually sent.
            remaining=int(value)
            if remaining>MAX_REQUEST:
                gate=self.server.gate
                if isinstance(gate,Gate):
                    gate.oversize(remaining)
                self.send_error(400)
                return
            chunks=[]
            while remaining>0:
                chunk=self.rfile.read(min(remaining,64*1024))
                if not chunk:
                    raise ValueError()
                chunks.append(chunk)
                remaining-=len(chunk)
            body=b''.join(chunks)
            del chunks
        except (ValueError,OSError):
            self.send_error(400)
            return
        gate=self.server.gate
        with _processing(self, gate):
            status,typ,response=gate.request(body,self.headers)
        self.send_response(status)
        self.send_header('Content-Type',typ)
        self.send_header('Content-Length',str(len(response)))
        self.end_headers()
        self.wfile.write(response)
        if gate.attempt and status==200:
            gate.ledger.mark_request(gate.attempt,delivered=1)

class Server(socketserver.UnixStreamServer):
    def get_request(self):
        sock,addr=super().get_request()
        sock.settimeout(30)
        return sock,addr
    def handle_error(self,*args):
        self.gate.stop='transport_error'

@contextlib.contextmanager
def serve(folder,gate):
    folder.mkdir(mode=0o711)
    addr=folder/'api'
    os.chmod(folder,0o711)
    with Server(str(addr),Handler) as srv:
        os.chown(addr,65532,65532)
        os.chmod(addr,0o600)
        srv.gate=gate
        thread=threading.Thread(target=srv.serve_forever,kwargs={'poll_interval':.1},daemon=True)
        thread.start()
        try:
            yield
        finally:
            srv.shutdown()
            thread.join()
            addr.unlink(missing_ok=True)
