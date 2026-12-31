import json
from tests.test_core import Fixture
from relay import transport,diagnostics,engine

class Diagnostics(Fixture):
    def setUp(self):
        super().setUp()
        self.submit()
        self.key=self.db.claim()
        self.data=json.dumps(dict(model=self.cfg['model'],instructions='Example',stream=True,
              input=[dict(type='message',role='user',content='Test')])).encode()
        self.led=self.db.ledger

    def gate(self,send):
        return transport.Gate(self.db,self.key,self.cfg,'fixture',send)

    def test_coverage_and_duplicate(self):
        def response(i,o,c,r):
            return dict(status='completed',id='resp-'+str(i),output=[],usage=dict(
                input_tokens=i,output_tokens=o,total_tokens=i+o,
                input_tokens_details=dict(cached_tokens=c),output_tokens_details=dict(reasoning_tokens=r)))
        sse=('data: '+json.dumps(dict(type='response.completed',response=response(1500,300,900,120)))+'\n\n').encode()
        responses=iter([(200,'application/json',json.dumps(response(1000,200,600,80)).encode()),
                        (200,'text/event-stream',sse),(200,'text/event-stream',sse+sse)])
        gate=self.gate(lambda *_: next(responses))
        self.assertEqual([gate.request(self.data)[0] for _ in range(3)],[200,200,400])
        t=self.led.usage_totals()
        self.assertEqual([t[k] for k in ('requests','verified_requests','input_tokens','output_tokens',
            'total_tokens','cached_input_tokens','reasoning_tokens')],[3,2,2500,500,3000,1500,200])
        self.assertEqual(self.led.requests()[0]['response_id'],'resp-1000')

    def test_region_denial_is_scoped_and_redacted(self):
        body=b'{"error":{"type":"permission_error","code":"region_not_supported","message":"PRIVATE_SENTINEL"}}'
        error=diagnostics.classify(403,body)
        self.assertEqual((error['code'],error['confidence'],error['meta']['scope']),
                         ('region_not_supported','structured','destination'))
        gate=self.gate(lambda *_:(403,'',body))
        self.assertEqual(gate.request(self.data)[0],403)
        self.assertFalse(self.led.errors(gate.sid,gate.attempt)[0]['retryable'])
        self.assertEqual(self.db.meta('hold:'+gate.api_base_url)['code'],'region_not_supported')
        self.assertNotIn('PRIVATE_SENTINEL',str(error))

    def test_diagnose(self):
        for status in (400,401,403,429,502,503,524):
            gate=self.gate(lambda *_:(status,'',b'{"error":{"message":"PRIVATE_SENTINEL"}}'))
            self.assertEqual(gate.request(self.data)[0],403 if status==403 else 400)
            self.assertEqual(self.led.request(gate.attempt)['upstream_status'],status)
        for key in diagnostics.LIMITS:
            fault=diagnostics.classify(429,json.dumps({'error':{'code':key}}).encode(),'120')
            self.assertEqual((fault['code'],fault['meta']['retry_after']),(key,120))
        self.assertNotIn(b'PRIVATE_SENTINEL',self.db.path.read_bytes())
        self.assertEqual(engine.available(self.db,self.cfg,0),0)

    def test_permission_error_hints_are_tentative_and_private(self):
        for phrase,code in [
            ('账号因长期对话通过率过低已暂停 API 调用', 'account_suspended'),
            ('仅支持受支持的编程客户端', 'unsupported_client'),
            ('invalid API key', 'invalid_api_key'),
        ]:
            body=json.dumps(dict(code='permission_error',message=phrase+' PRIVATE_SENTINEL')).encode()
            error=diagnostics.classify(403,body)
            self.assertEqual((error['code'],error['confidence']),(code,'hint'))
            self.assertNotIn('PRIVATE_SENTINEL',str(error))
        dual=b'{"error":{"message":"unsupported client or invalid API key"}}'
        self.assertEqual(diagnostics.classify(403,dual)['code'],'http_403')
        html=diagnostics.classify(403,b'<html>unsupported client PRIVATE_SENTINEL</html>')
        self.assertEqual((html['code'],html['evidence']),('http_403','html'))
        self.assertNotIn('PRIVATE_SENTINEL',str(html))

    def test_bad_requests_keep_only_approved_field_names(self):
        for field in ('reasoning.effort','tool_choice','max_output_tokens','additional_tools'):
            error=diagnostics.classify(400,json.dumps(dict(error=dict(
                param=field,code='PRIVATE_SENTINEL',message='PRIVATE_SENTINEL'))).encode())
            self.assertEqual(error['evidence'],'structured/'+diagnostics.BAD_FIELDS[field])
            self.assertEqual(error['confidence'],'structured')
            self.assertNotIn('PRIVATE_SENTINEL',str(error))
        for msg,field in [('reasoning effort: PRIVATE_SENTINEL','reasoning_effort'),
                          ('缺少思考密文或推理参数不符合规范','reasoning_context'),
                          ('当前不支持服务端搜索或执行工具','tools')]:
            error=diagnostics.classify(400,json.dumps(dict(error=dict(
                param='PRIVATE_SENTINEL',message=msg))).encode())
            self.assertEqual(error['evidence'],'hint/'+field)
            self.assertEqual(error['confidence'],'hint')
            self.assertNotIn('PRIVATE_SENTINEL',str(error))
        for err in (dict(message='reasoning.effort and tool_choice'),dict(param=['tools']),
                    dict(param='PRIVATE_SENTINEL',message='PRIVATE_SENTINEL')):
            result=diagnostics.classify(400,json.dumps(err).encode())
            self.assertEqual(result['code'],'http_400')
            self.assertNotIn('PRIVATE_SENTINEL',str(result))
        stop=diagnostics.classify(400,b'{"error":{"code":"safety_lock","param":"tools"}}')
        self.assertEqual(stop['code'],'safety_lock')

    def test_structured_rejection_scopes_and_no_raw_body(self):
        for status, code, expected in (
            (400, 'secret_detected', 'sensitive_material_rejected'),
            (403, 'auto_review_not_allowed', 'auto_review_not_allowed'),
            (403, 'unknown', 'http_403'), (429, 'quota_exceeded', 'quota_exceeded'),
            (429, 'rate_limit_exceeded', 'rate_limit_exceeded'),
            (429, 'capacity_exceeded', 'capacity_exceeded')):
            body = json.dumps({'error': {'code': code, 'message': 'SAMPLE_DATA'}}).encode()
            item = diagnostics.classify(status, body, '35')
            self.assertEqual(item['code'], expected)
            self.assertNotIn('SAMPLE_DATA', str(item))
            self.assertEqual(item['meta']['retry_after'], 35)

    def test_tool_rule_is_reported_without_untrusted_text(self):
        result=diagnostics.response_rejection('sensitive_tool_arguments')
        self.assertEqual(result['evidence'],'sensitive_tool_arguments')
        self.assertEqual(result['code'],'sensitive_response')
        self.assertEqual(diagnostics.response_rejection('SYNTHETIC')['evidence'],'unknown_rule')

    def test_timeout_and_rejected(self):
        def timeout(*args):
            raise TimeoutError('PRIVATE_SENTINEL')
        g=self.gate(timeout)
        self.assertEqual(g.request(self.data)[0],400)
        self.assertEqual(self.led.request(g.attempt)['terminal'],'timeout')
        g=self.gate(timeout)
        self.assertEqual(g.request(b'invalid')[0],400)
        row=self.led.request(g.attempt)
        self.assertEqual((row['sent'],row['total_tokens']),(0,0))
        self.assertNotIn(b'PRIVATE_SENTINEL',self.db.path.read_bytes())

    def test_verify(self):
        def run(db,k,cfg,secret,work,gate,prompt):
            (work/'a.py').write_text('x = 2\n')
            return 'done','DONE changed value'
        self.assertEqual(engine.execute(self.db,self.key,self.cfg,'fixture',run,lambda *_:1)[0],'failed')
        self.assertEqual(self.led.errors()[0]['stage'],'verification')
