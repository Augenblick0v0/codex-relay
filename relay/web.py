"""Local Relay dashboard. HTTPS frontend and a separate Unix-only config broker."""
from __future__ import annotations
import hashlib
import hmac
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import socketserver
import ssl
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

ROOT = Path('/var/lib/codex-relay')
CONF = Path('/etc/codex-relay')
STATIC = Path(__file__).resolve().parent.parent/'web'
SOCK = '/run/codex-relay-web/config.sock'
MAX_BODY = 131072
MAX_VISION_CONFIG = 512 * 1024  # Eight profiles with long prompts and separate write-only keys.
MAX_ATTACHMENT = 8*1024**2 + 4096
ASSETS = {'/': ('index.html', 'text/html'), '/app.js': ('app.js', 'text/javascript'),
          '/app.css': ('app.css', 'text/css'), '/extras.js': ('extras.js', 'text/javascript'),
          '/extras.css': ('extras.css', 'text/css'), '/switch.svg': ('switch.svg','image/svg+xml'),
          '/dashboard.js': ('dashboard.js', 'text/javascript'),
          '/dashboard.css': ('dashboard.css', 'text/css')}
COOKIE = '__Host-relay'
TTL = 8*3600
ACCOUNT_SYNC_INTERVALS = (0, 1, 5, 15, 30, 60)

def encode(obj):
    return json.dumps(obj,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode()

def account_sync_settings(payload):
    if type(payload) is not dict or set(payload) not in (
            {'auto_minutes', 'version'}, {'auto_minutes', 'version', 'judgment_minutes'}):
        raise ValueError()
    auto_minutes, version = payload['auto_minutes'], payload['version']
    if (type(auto_minutes) is not int or auto_minutes not in ACCOUNT_SYNC_INTERVALS
            or type(version) is not int):
        raise ValueError()
    out = {'auto_minutes': auto_minutes, 'version': version}
    if 'judgment_minutes' in payload:
        judgment_minutes = payload['judgment_minutes']
        if (type(judgment_minutes) is not int
                or judgment_minutes not in ACCOUNT_SYNC_INTERVALS):
            raise ValueError()
        out['judgment_minutes'] = judgment_minutes
    return out

def operation(msg):
    from .webconfig import read_config, save_config
    from .webstate import snapshot
    from . import dashboard, webextras
    op = msg['op']
    if op=='account_sync':
        action=msg.get('action')
        if type(action) is not str or action not in ('read','refresh','settings'):
            raise ValueError()
        payload=msg.get('payload')
        if type(payload) is not dict:
            raise ValueError()
        if action=='settings':
            payload=account_sync_settings(payload)
        elif payload:
            raise ValueError()
        from .account_sync import handle
        return handle(ROOT,action,payload)
    if op=='read':
        config=read_config(CONF)
        state=snapshot(ROOT)
        now=time.time()
        limit=dashboard.dispatch_limit(ROOT,config['values'],state.get('account'),dashboard._now_dt(now))
        return dict(config=config,state=state,now=int(now),effective_limit=limit)
    if op=='save':
        if type(msg.get('values')) is not dict or type(msg.get('version')) is not str:
            raise ValueError()
        return {'config':save_config(CONF,msg['values'],msg['version'],msg.get('confirm') is True,
                                     msg.get('api_key',''),msg.get('clear_key',False))}
    if op=='vision_test':
        from . import media
        return {'test':media.synthetic(ROOT,CONF,msg.get('payload',{}))}
    if op=='vision_attachment':
        from . import media
        return media.upload(ROOT,CONF,msg['payload'])
    if op=='dash_resume':
        return dashboard.resume(ROOT,CONF,msg.get('error_id'))
    if op=='vision_read':
        return webextras.vision_view(CONF)
    if op=='vision_save':
        return webextras.vision_save(CONF,msg.get('values'),msg.get('version'),
                                     msg.get('api_key'),msg.get('api_key_profile'),
                                     msg.get('clear_key_profile'),msg.get('key_updates'))
    if op=='vision_enabled':
        return webextras.vision_set_enabled(CONF,msg.get('enabled'),msg.get('version'))
    if op=='vision_rollback':
        return webextras.vision_rollback(CONF,msg.get('snapshot_id'),msg.get('version'))
    if op=='updates_read':
        return webextras.updates_view(ROOT,CONF)
    if op=='updates_save':
        return webextras.save_update_settings(CONF,msg.get('values'),msg.get('version'))
    if op=='updates_action':
        return webextras.request_update_action(CONF,msg.get('action'),msg.get('action_id'),
                                               msg.get('version'))
    if op=='dash_overview':
        return dashboard.overview(ROOT, CONF, state=snapshot(ROOT), config=read_config(CONF))
    if op=='dash_sessions':
        return dashboard.sessions_page(ROOT, q=msg.get('q',''), page=msg.get('page',1),
                                       size=msg.get('size',20), day=msg.get('day'))
    if op=='dash_session':
        return dashboard.session_detail(ROOT, msg.get('id'), limit=msg.get('limit',200), conf=CONF)
    if op=='dash_retry_task':
        from .store import Store
        from .recovery import resume
        return resume(Store(ROOT), msg.get('run'), msg.get('name'), msg.get('version'))
    if op=='dash_todos':
        return dashboard.todos(ROOT, CONF)
    if op=='dash_consents':
        return dashboard.consents(ROOT)
    if op=='dash_consent_approve':
        return dashboard.approve_consent(ROOT, msg.get('consent_id'),
                                         confirm_vision=msg.get('confirm_vision') is True,
                                         confirm_untracked=msg.get('confirm_untracked') is True,
                                         attachments=msg.get('attachments'))
    if op=='dash_consent_revoke':
        return dashboard.revoke_consent(ROOT, msg.get('consent_id'))
    if op=='dash_answer':
        return dashboard.answer_human(ROOT, msg.get('run'), msg.get('name'),
                                      msg.get('version'), msg.get('text'))
    if op=='dash_quota':
        return dashboard.quota_page(ROOT, CONF)
    if op=='dash_statement':
        return dashboard.save_statement(ROOT, CONF, None if msg.get('clear') is True
                                        else msg.get('payload'))
    if op=='dash_policy_read':
        return dashboard.policy_view(CONF)
    if op=='dash_policy_save':
        return dashboard.save_policy(CONF, msg.get('values'), msg.get('version'))
    if op=='dash_export':
        return dashboard.export_view(ROOT, msg.get('session_id'), msg.get('day'))
    if op=='dash_review':
        return dashboard.review_html(ROOT, msg.get('run'))
    raise ValueError()

class Broker(socketserver.StreamRequestHandler):
    timeout=5
    def handle(self):
        try:
            buf=self.rfile.readline(MAX_ATTACHMENT*2+1)
            if len(buf)>MAX_ATTACHMENT*2:
                raise ValueError()
            result=operation(json.loads(buf))
            self.wfile.write(encode(result))
        except ValueError as exc:
            # The configuration module exposes static validation messages only.
            message=str(exc)
            self.wfile.write(encode({'error':message if message and len(message)<180 and
                any('\u4e00'<=ch<='\u9fff' for ch in message) else '参数错误，请检查配置。'}))
        except Exception:
            self.wfile.write(encode({'error':'无法读取或保存，检查本机服务。'}))

def broker():
    Path(SOCK).unlink(missing_ok=True)
    with socketserver.UnixStreamServer(SOCK,Broker) as service:
        os.chmod(SOCK,0o660)
        service.serve_forever()

def request_broker(message):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(10)
        client.connect(SOCK)
        client.sendall(encode(message)+b'\n')
        with client.makefile('rb') as fp:
            return json.loads(fp.read(16*1024**2))

class Auth:
    def __init__(self,password):
        self.password=hashlib.sha256(password).digest()
        self.sessions={}
        self.attempts={}
        self.lock=threading.Lock()

    def login(self,ip,password):
        now=time.monotonic()
        with self.lock:
            times=[t for t in self.attempts.get(ip,[]) if now-t<60]
            if len(times)>=6:
                return 429,None
            if not isinstance(password,str) or not hmac.compare_digest(
                    hashlib.sha256(password.encode()).digest(),self.password):
                self.attempts[ip]=times+[now]
                return 401,None
            self.attempts.pop(ip,None)
            self.sessions={k:v for k,v in self.sessions.items() if v[1]>now}
            if len(self.sessions)>=64:
                del self.sessions[next(iter(self.sessions))]
            token=secrets.token_urlsafe(36)
            self.sessions[token]=(ip,now+TTL)
            return 200,token

    def check(self,ip,token,logout=False):
        with self.lock:
            value=self.sessions.get(token)
            if not value or value[0]!=ip or value[1]<=time.monotonic():
                return False
            if logout:
                self.sessions.pop(token,None)
            return True

class Console(BaseHTTPRequestHandler):
    server_version='Relay'
    sys_version=''
    def log_message(self,*args):
        pass
    def reply(self,status,data,kind='application/json',cookie=None):
        body=data if isinstance(data,bytes) else encode(data)
        self.send_response(status)
        self.send_header('Content-Type',kind+'; charset=utf-8')
        self.send_header('Content-Length',str(len(body)))
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('X-Frame-Options','DENY')
        self.send_header('Referrer-Policy','no-referrer')
        self.send_header('Content-Security-Policy',"default-src 'self'; style-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'")
        if cookie is not None:
            self.send_header('Set-Cookie',f'{COOKIE}={cookie}; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age={TTL if cookie else 0}')
        self.end_headers()
        self.wfile.write(body)
    def _query(self):
        try:
            parsed=urlsplit(self.path)
            values=parse_qs(parsed.query,keep_blank_values=True,max_num_fields=30)
        except (ValueError,UnicodeError):
            return {}
        return {key:(items[0] if items else '')[:400] for key,items in values.items()}

    def do_GET(self):
        self.process(False)
    def do_POST(self):
        self.process(True)
    def process(self,post):
        ip=self.client_address[0]
        if self.headers.get('Host')!=self.server.host:
            return self.reply(403,{'error':'访问地址不匹配'})
        path=self.path.partition('?')[0]
        if not post and self.path in ASSETS:
            name,kind=ASSETS[self.path]
            return self.reply(200,(STATIC/name).read_bytes(),kind)
        try:
            token=SimpleCookie(self.headers.get('Cookie',''))[COOKIE].value
        except Exception:
            token=''
        if post:
            if (self.headers.get('Origin')!='https://'+self.server.host or
                self.headers.get('X-Relay-UI')!='1' or self.headers.get_content_type()!='application/json'
                or self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length',[]))!=1):
                return self.reply(403,{'error':'请从管理页面操作'})
            try:
                n=int(self.headers['Content-Length'])
                limit=MAX_BODY
                if path in ('/api/vision', '/api/vision/attachment'):
                    if not self.server.auth.check(ip,token):
                        return self.reply(401,{'error':'请登录管理台'})
                    limit=MAX_ATTACHMENT if path.endswith('/attachment') else MAX_VISION_CONFIG
                if not 0<n<=limit:
                    raise ValueError()
                data=json.loads(self.rfile.read(n))
                if not isinstance(data,dict):
                    raise ValueError()
            except (ValueError,RecursionError):
                return self.reply(400,{'error':'请求格式或长度不正确'})
            if path=='/api/login':
                code,token=self.server.auth.login(ip,data.get('password'))
                return self.reply(code,{'ok':True} if token else {'error':'请稍后重试' if code==429 else '管理密码不正确'},cookie=token)
        logout=post and path=='/api/logout'
        if not self.server.auth.check(ip,token,logout):
            return self.reply(401,{'error':'请登录管理台'})
        if logout:
            return self.reply(200,{'ok':True},cookie='')
        if path in ('/api/account-sync','/api/account-sync/refresh','/api/account-sync/settings') and self.path!=path:
            return self.reply(400,{'error':'请求参数不正确'})
        if not post and path=='/api/account-sync':
            if (self.headers.get('Content-Length') not in (None,'0')
                    or self.headers.get('Transfer-Encoding')):
                return self.reply(400,{'error':'请求参数不正确'})
            msg={'op':'account_sync','action':'read','payload':{}}
        elif post and path=='/api/account-sync/refresh':
            if data:
                return self.reply(400,{'error':'请求参数不正确'})
            msg={'op':'account_sync','action':'refresh','payload':{}}
        elif post and path=='/api/account-sync/settings':
            try:
                settings=account_sync_settings(data)
            except ValueError:
                return self.reply(400,{'error':'请求参数不正确'})
            msg={'op':'account_sync','action':'settings','payload':settings}
        elif not post and path=='/api/overview':
            msg={'op':'read'}
        elif post and path=='/api/config':
            msg={'op':'save','values':data.get('values'),'version':data.get('version'),
                 'confirm':data.get('confirm') is True,
                 'api_key':data.get('api_key',''),'clear_key':data.get('clear_key',False)}
        elif post and path=='/api/dashboard/retry-task':
            msg={'op':'dash_retry_task', 'run':data.get('run'),
                 'name':data.get('name'), 'version':data.get('version')}
        elif post and path=='/api/dashboard/resume':
            msg={'op':'dash_resume','error_id':data.get('error_id')}
        elif path=='/api/vision/test':
            msg={'op':'vision_test','payload':{'version':data.get('version'),'confirm':data.get('confirm') is True} if post else {}}
        elif post and path=='/api/vision/attachment':
            msg={'op':'vision_attachment','payload':{k:data.get(k) for k in ('consent','task','image')}}
        elif not post and path=='/api/vision':
            msg={'op':'vision_read'}
        elif post and path=='/api/vision':
            msg={'op':'vision_save','values':data.get('values'),'version':data.get('version'),
                 'api_key':data.get('api_key'),'api_key_profile':data.get('api_key_profile'),
                 'clear_key_profile':data.get('clear_key_profile'),
                 'key_updates':data.get('key_updates')}
        elif post and path=='/api/vision/enabled':
            msg={'op':'vision_enabled','enabled':data.get('enabled'),'version':data.get('version')}
        elif post and path=='/api/vision/rollback':
            msg={'op':'vision_rollback','snapshot_id':data.get('snapshot_id'),
                 'version':data.get('version')}
        elif not post and path=='/api/updates':
            msg={'op':'updates_read'}
        elif post and path=='/api/updates':
            msg={'op':'updates_save','values':data.get('values'),'version':data.get('version')}
        elif post and path=='/api/updates/action':
            msg={'op':'updates_action','action':data.get('action'),
                 'action_id':data.get('action_id'),'version':data.get('version')}
        elif not post and path=='/api/dashboard/overview':
            msg={'op':'dash_overview'}
        elif not post and path=='/api/dashboard/sessions':
            query=self._query()
            msg={'op':'dash_sessions','q':query.get('q',''),'page':query.get('page','1'),
                 'size':query.get('size','20'),'day':query.get('day','') or None}
        elif not post and path=='/api/dashboard/session':
            query=self._query()
            msg={'op':'dash_session','id':query.get('id',''),'limit':query.get('limit','200')}
        elif not post and path=='/api/dashboard/todos':
            msg={'op':'dash_todos'}
        elif not post and path=='/api/dashboard/consents':
            msg={'op':'dash_consents'}
        elif post and path=='/api/dashboard/consent/approve':
            msg={'op':'dash_consent_approve','consent_id':data.get('consent_id'),
                 'confirm_vision':data.get('confirm_vision') is True,
                 'confirm_untracked':data.get('confirm_untracked') is True,'attachments':data.get('attachments')}
        elif post and path=='/api/dashboard/consent/revoke':
            msg={'op':'dash_consent_revoke','consent_id':data.get('consent_id')}
        elif post and path=='/api/dashboard/answer':
            msg={'op':'dash_answer','run':data.get('run'),'name':data.get('name'),
                 'version':data.get('version'),'text':data.get('text')}
        elif not post and path=='/api/dashboard/quota':
            msg={'op':'dash_quota'}
        elif post and path=='/api/dashboard/statement':
            msg={'op':'dash_statement','clear':data.get('clear') is True,
                 'payload':data.get('payload')}
        elif not post and path=='/api/dashboard/policy':
            msg={'op':'dash_policy_read'}
        elif post and path=='/api/dashboard/policy':
            msg={'op':'dash_policy_save','values':data.get('values'),'version':data.get('version','')}
        elif not post and path=='/api/dashboard/export':
            query=self._query()
            msg={'op':'dash_export','session_id':query.get('session_id') or None,
                 'day':query.get('day') or None}
        elif not post and path=='/api/dashboard/review':
            query=self._query()
            msg={'op':'dash_review','run':query.get('run') or None}
        else:
            return self.reply(404,{'error':'页面不存在'})
        try:
            result=request_broker(msg)
        except Exception:
            return self.reply(503,{'error':'本机管理服务未响应'})
        self.reply(409 if isinstance(result,dict) and result.get('error') else 200,result)

class LAN(socketserver.ThreadingMixIn,HTTPServer):
    daemon_threads=True
    request_queue_size=32
    def verify_request(self,request,address):
        return ipaddress.ip_address(address[0]) in self.network
    def process_request_thread(self,request,address):
        request.settimeout(12)
        try:
            with self.context.wrap_socket(request,server_side=True) as conn:
                self.finish_request(conn,address)
        except (OSError,ssl.SSLError):
            request.close()

def read_listen(path):
    """Parse a small, non-executable list of settings shared by TLS setup and the server."""
    options = {
        'RELAY_WEB_BIND': '127.0.0.1',
        'RELAY_WEB_PORT': '18477',
        'RELAY_WEB_ALLOW': '127.0.0.1/32',
    }
    seen = set()
    for line in Path(path).read_text(encoding='ascii').splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        name, sep, value = line.partition('=')
        if not sep or name not in options or name in seen or not value:
            raise ValueError('Invalid or duplicate setting in listen.env')
        seen.add(name)
        options[name] = value
    address = ipaddress.IPv4Address(options['RELAY_WEB_BIND'])
    network = ipaddress.IPv4Network(options['RELAY_WEB_ALLOW'])
    port = options['RELAY_WEB_PORT']
    if not port.isdecimal() or not 1024 <= int(port) <= 65535:
        raise ValueError('RELAY_WEB_PORT must be between 1024 and 65535')
    allowed = ('127.0.0.0/8', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')
    ranges = tuple(ipaddress.IPv4Network(block) for block in allowed)
    if not any(address in block for block in ranges):
        raise ValueError('Use a loopback or private IPv4 address for RELAY_WEB_BIND')
    if not any(network.subnet_of(block) for block in ranges):
        raise ValueError('RELAY_WEB_ALLOW must be a loopback or private IPv4 subnet')
    if address.is_loopback != network.is_loopback:
        raise ValueError('Use matching loopback or LAN settings for both bind and allow')
    return str(address), int(port), network


def serve():
    directory=Path(os.environ['CREDENTIALS_DIRECTORY'])
    address,port,network=read_listen(directory/'listen')
    password=(directory/'password').read_bytes().strip()
    if len(password)<16:
        raise RuntimeError('missing credentials')
    with LAN((address,port),Console) as srv:
        srv.host=f'{address}:{port}'
        srv.network=network
        srv.auth=Auth(password)
        srv.context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        srv.context.minimum_version=ssl.TLSVersion.TLSv1_2
        srv.context.load_cert_chain(directory/'cert',directory/'key')
        srv.serve_forever()

if __name__=='__main__':
    {'broker':broker,'serve':serve}[sys.argv[1]]()
