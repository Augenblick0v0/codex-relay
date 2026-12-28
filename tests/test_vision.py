"""relay.vision 的离线验收：合成截图 + 本地模拟提供方，不联网、不接触真实凭据。"""
import base64
import copy
import functools
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PIL import Image, ImageDraw

from relay import vision_config
from relay.vision import SessionContext, VisionError, VisionRefusal, VisionService, parse_vision_reply


DEMO_VALUE = 'sk-test-' + '0' * 16


def make_reply(answer='图中可见一个按钮。', *, visible=None, differences=None,
               uncovered=None, confidence='high', usage=None):
    payload = {'answer': answer, 'visible_text': visible if visible is not None else
               [{'text': '保存', 'bbox': [0.1, 0.2, 0.4, 0.5], 'confidence': 'high'}],
               'differences': differences or [], 'uncovered': uncovered or [],
               'confidence': confidence}
    out = {'choices': [{'message': {'content': json.dumps(payload, ensure_ascii=False)}}]}
    if usage is not None:
        out['usage'] = usage
    return out


class MockVisionProvider:
    """只监听 127.0.0.1 的假 OpenAI 兼容视觉端点，记录每次请求。"""

    def __init__(self):
        self.requests = []
        self.responses = []
        self.delay = None
        self.server = None
        self.thread = None

    @property
    def base_url(self):
        return 'http://127.0.0.1:%d' % self.server.server_address[1]

    def start(self):
        provider = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def do_POST(self):
                try:
                    length = int(self.headers.get('Content-Length') or 0)
                    body = self.rfile.read(length)
                    payload = json.loads(body.decode('utf-8'))
                except Exception:
                    self.send_response(400)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                provider.requests.append({
                    'path': self.path,
                    'headers': {k.lower(): v for k, v in self.headers.items()},
                    'body': payload,
                })
                if provider.delay:
                    import time
                    time.sleep(provider.delay)
                if provider.responses:
                    item = provider.responses.pop(0)
                else:
                    item = (200, make_reply())
                if callable(item):
                    item = item(payload)
                status, obj = item
                raw = obj.encode('utf-8') if isinstance(obj, str) else json.dumps(obj).encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.05})
        self.thread.daemon = True
        self.thread.start()
        return self

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        if self.thread is not None:
            self.thread.join(timeout=3)
            self.thread = None


class VisionTestBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'host'
        self.work = Path(tmp.name) / 'work'
        self.work.mkdir(parents=True)
        self.cdir = Path(tmp.name) / 'etc'
        self.cdir.mkdir()
        self.provider = MockVisionProvider().start()
        self.addCleanup(self.provider.stop)
        vision_config.write_allowlist(self.cdir, [{'protocol': 'openai', 'url': self.provider.base_url}])
        self.configure()
        self.ctx = SessionContext('sess-1', self.work, run='run-1', task='task-1')

    def profile(self, **overrides):
        p = copy.deepcopy(vision_config.PROFILE_DEFAULTS)
        p.update({'id': 'main', 'name': '测试主视觉', 'protocol': 'openai',
                  'api_base_url': self.provider.base_url, 'model': 'mock-vlm',
                  'auth': 'bearer', 'timeout_seconds': 10})
        p.update(overrides)
        return p

    def configure(self, enabled=True, **overrides):
        cfg = vision_config.default_config()
        cfg['enabled'] = enabled
        cfg['default_profile'] = 'main'
        cfg['profiles'] = [self.profile(**overrides)]
        vision_config.save_config(self.cdir, cfg, None, api_key=DEMO_VALUE,
                                  api_key_profile='main')
        self.service = VisionService(self.root, config_dir=self.cdir)

    def make_png(self, name, size=(320, 240), color=(235, 235, 235)):
        path = self.work / name
        img = Image.new('RGB', size, color)
        draw = ImageDraw.Draw(img)
        draw.rectangle([10, 10, size[0] - 10, size[1] - 10], outline=(30, 30, 30), width=2)
        draw.text((20, 20), 'Save', fill=(0, 0, 0))
        img.save(path)
        return path

    def register(self, name='shot.png', size=(320, 240), ctx=None):
        path = self.make_png(name, size)
        return self.service.register_image(ctx or self.ctx, str(path))['attachment_id']

    def assertCode(self, code, fn, cls=VisionError):
        with self.assertRaises(cls) as caught:
            fn()
        self.assertEqual(getattr(caught.exception, 'code', ''), code)
        return caught.exception


class VisionRoundTripTests(VisionTestBase):
    def test_single_image_round_trip_and_separate_ledger(self):
        aid = self.register()
        self.provider.responses.append((200, make_reply(
            usage={'prompt_tokens': 1234, 'completion_tokens': 56, 'total_tokens': 1290})))
        result = self.service.analyze(self.ctx, [aid], '按钮写的是什么？', call_id='vc_test1')
        self.assertEqual(result['ok'], True)
        self.assertEqual(result['answer'], '图中可见一个按钮。')
        self.assertEqual(result['coverage'], {'scope': 'whole', 'blocks': 1, 'attachments': 1, 'requests': 1})
        self.assertEqual(result['usage']['total_tokens'], 1290)
        self.assertFalse(result.get('duplicate', False))
        self.assertEqual(len(self.provider.requests), 1)
        sent = self.provider.requests[0]
        self.assertEqual(sent['path'], '/v1/chat/completions')
        self.assertEqual(sent['headers'].get('authorization'), 'Bearer ' + DEMO_VALUE)
        body = sent['body']
        self.assertEqual(body['model'], 'mock-vlm')
        text = body['messages'][1]['content'][0]['text']
        self.assertIn('按钮写的是什么？', text)
        image_part = body['messages'][1]['content'][1]
        self.assertTrue(image_part['image_url']['url'].startswith('data:image/jpeg;base64,'))
        # 返回和独立分账里不能出现原图路径、Base64 或视觉密钥。
        dump = json.dumps(result, ensure_ascii=False)
        for secretish in (str(self.work), 'base64', DEMO_VALUE):
            self.assertNotIn(secretish, dump)
        row = self.service.calls.find('vc_test1')
        self.assertEqual(row['state'], 'done')
        self.assertEqual(row['status'], 'ok')
        self.assertEqual(row['session_id'], 'sess-1')
        self.assertEqual(row['input_tokens'], 1234)
        self.assertEqual(row['tokens'] if 'tokens' in row else row['total_tokens'], 1290)
        self.assertNotIn('base64', row['response'])
        self.assertNotIn(DEMO_VALUE, row['response'])
        stats = self.service.stats('sess-1')
        self.assertEqual(stats['calls'], 1)
        self.assertEqual(stats['done'], 1)
        self.assertEqual(stats['total_tokens'], 1290)
        # 独立分账：主 ledger 不在同一路径，且 ledger 文件位于视觉自己的 root 下。
        self.assertTrue((self.root / 'vision.sqlite3').exists())
        diag = self.service.diagnostics('sess-1')
        self.assertEqual(diag['ledger']['calls'], 1)
        self.assertNotIn('response', diag['recent_calls'][0])
        self.assertNotIn(DEMO_VALUE, json.dumps(diag, ensure_ascii=False))

    def test_duplicate_call_id_is_one_call_and_new_region_question_is_two(self):
        aid = self.register('shot.png', size=(600, 400))
        first = self.service.analyze(self.ctx, [aid], '整张图是什么？', call_id='vc_dup')
        again = self.service.analyze(self.ctx, [aid], '整张图是什么？', call_id='vc_dup')
        self.assertTrue(again['duplicate'])
        self.assertEqual(again['answer'], first['answer'])
        self.assertEqual(len(self.provider.requests), 1)
        # 主动提出新的局部问题 -> 第 2 次调用。
        self.provider.responses.append((200, make_reply(answer='局部是保存按钮。')))
        local = self.service.analyze(self.ctx, [aid], '左上角是什么？', region={'x': 0, 'y': 0, 'w': 200, 'h': 150},
                                     call_id='vc_local')
        self.assertEqual(local['coverage']['scope'], 'region')
        self.assertEqual(local['answer'], '局部是保存按钮。')
        self.assertEqual(len(self.provider.requests), 2)
        self.assertEqual(self.service.stats('sess-1')['calls'], 2)

    def test_cache_is_not_used_for_a_different_call_id(self):
        aid = self.register()
        self.service.analyze(self.ctx, [aid], '同样问题', call_id='vc_a1')
        self.service.analyze(self.ctx, [aid], '同样问题', call_id='vc_a2')
        self.assertEqual(len(self.provider.requests), 2)

    def test_differences_and_uncovered_pass_through(self):
        aid = self.register('diff-a.png')
        aid2 = self.register('diff-b.png')
        self.configure(max_images=2, allow_multi_image=True)
        self.provider.responses.append((200, make_reply(answer='有一处变化', differences=['按钮从蓝色变为灰色'],
                                                          uncovered=['右侧被裁切的区域'])))
        self.provider.responses.append((200, make_reply(answer='有一处变化', differences=['按钮从蓝色变为灰色'],
                                                          uncovered=['右侧被裁切的区域'])))
        result = self.service.analyze(self.ctx, [aid, aid2], '前后两张图有什么差异？', call_id='vc_diff')
        self.assertEqual(result['differences'], ['按钮从蓝色变为灰色'])
        self.assertEqual(result['uncovered'], ['右侧被裁切的区域'])
        self.assertEqual(len(self.provider.requests), 1)

    def test_incomplete_plain_text_reply_is_marked_unknown(self):
        aid = self.register()
        self.provider.responses.append((200, {'choices': [{'message': {'content': '只有一句话'}}]}))
        result = self.service.analyze(self.ctx, [aid], '看图', call_id='vc_plain')
        self.assertEqual(result['answer'], '只有一句话')
        self.assertEqual(result['confidence'], 'unknown')
        self.assertIn('请勿当作确定结论', result['confidence_note'])

    def test_empty_choices_is_an_error_and_ledger_marks_error(self):
        aid = self.register()
        self.provider.responses.append((200, {'choices': []}))
        self.assertCode('vision_invalid_response', lambda: self.service.analyze(
            self.ctx, [aid], '看图', call_id='vc_empty'))
        row = self.service.calls.find('vc_empty')
        self.assertEqual(row['state'], 'error')
        self.assertEqual(row['error_code'], 'vision_invalid_response')

    def test_missing_usage_and_parse_bounds(self):
        parsed = parse_vision_reply('{"answer":"a","confidence":"nonsense"}')
        self.assertEqual(parsed['confidence'], 'unknown')
        self.assertEqual(parsed['answer'], 'a')


class VisionPolicyTests(VisionTestBase):
    def test_disabled_config_is_zero_outbound(self):
        self.configure(enabled=False)
        aid = self.register()
        self.assertCode('vision_disabled', lambda: self.service.analyze(self.ctx, [aid], '看图'))
        self.assertEqual(len(self.provider.requests), 0)
        self.assertEqual(self.service.stats('sess-1')['calls'], 0)

    def test_disable_after_success_blocks_the_next_request(self):
        aid = self.register()
        self.service.analyze(self.ctx, [aid], '第一次', call_id='vc_pre_off')
        view = vision_config.read_config(self.cdir)
        vision_config.set_enabled(self.cdir, False, view['version'])
        self.assertCode('vision_disabled', lambda: self.service.analyze(
            self.ctx, [aid], '第二次', call_id='vc_after_off'))
        self.assertEqual(len(self.provider.requests), 1)

    def test_unauthorized_and_revoked_is_zero_outbound(self):
        aid = self.register()
        gate = {'ok': True}
        svc = VisionService(self.root, config_dir=self.cdir,
                            is_authorized=lambda ctx, ids: gate['ok'])
        svc.analyze(self.ctx, [aid], '看图', call_id='vc_auth1')
        self.assertEqual(len(self.provider.requests), 1)
        gate['ok'] = False
        self.assertCode('vision_not_authorized', lambda: svc.analyze(
            self.ctx, [aid], '再看一下', call_id='vc_auth2'))
        self.assertEqual(len(self.provider.requests), 1)
        self.assertIsNone(svc.calls.find('vc_auth2'))

    def test_cancelled_session_is_zero_outbound(self):
        aid = self.register()
        svc = VisionService(self.root, config_dir=self.cdir, is_session_active=lambda ctx: False)
        self.assertCode('session_inactive', lambda: svc.analyze(self.ctx, [aid], '看图'))
        self.assertEqual(len(self.provider.requests), 0)

    def test_cross_session_attachment_and_call_id_are_rejected(self):
        aid = self.register()
        other = SessionContext('sess-2', self.work, run='run-2', task='task-2')
        self.assertCode('attachment_not_found', lambda: self.service.analyze(other, [aid], '看图'))
        self.assertEqual(len(self.provider.requests), 0)
        self.service.analyze(self.ctx, [aid], '看图', call_id='vc_session')
        other_path = self.make_png('other.png')
        aid2 = self.service.register_image(other, str(other_path))['attachment_id']
        self.assertCode('invalid_request', lambda: self.service.analyze(other, [aid2], '看图',
                                                                          call_id='vc_session'))
        self.assertEqual(len(self.provider.requests), 1)

    def test_expired_attachment_is_rejected_without_outbound(self):
        aid = self.register()
        path = self.root / 'attachments' / 'sess-1' / (aid + '.json')
        record = json.loads(path.read_text(encoding='utf-8'))
        record['expires_at'] = 1
        path.write_text(json.dumps(record), encoding='utf-8')
        self.assertCode('attachment_expired', lambda: self.service.analyze(self.ctx, [aid], '看图'))
        self.assertEqual(len(self.provider.requests), 0)

    def test_privacy_hits_in_question_and_model_output_are_blocked(self):
        aid = self.register()
        self.assertCode('content_blocked', lambda: self.service.analyze(
            self.ctx, [aid], 'password: hunter2'))
        self.assertEqual(len(self.provider.requests), 0)
        self.provider.responses.append((200, make_reply(answer='看到的密钥是 sk-' + 'a' * 30)))
        self.assertCode('vision_output_blocked', lambda: self.service.analyze(
            self.ctx, [aid], '图上写了什么？', call_id='vc_leak'))
        self.assertEqual(len(self.provider.requests), 1)
        self.assertEqual(self.service.calls.find('vc_leak')['state'], 'error')

    def test_region_and_multi_image_guards(self):
        aid = self.register()
        self.assertCode('invalid_region', lambda: self.service.analyze(
            self.ctx, [aid], '看图', region={'x': 300, 'y': 0, 'w': 50, 'h': 50}), VisionRefusal)
        # 多图默认关闭
        aid2 = self.register('shot2.png')
        self.configure(max_images=2, allow_multi_image=False)
        self.assertCode('multi_image_disabled', lambda: self.service.analyze(
            self.ctx, [aid, aid2], '对比两张图'), VisionRefusal)
        self.assertEqual(len(self.provider.requests), 0)


class VisionImageTests(VisionTestBase):
    def test_long_screenshot_splits_into_blocks_and_aggregates(self):
        self.configure(image_max_side=4096, image_tile_height=1000, image_max_tiles=4)
        # 3000 高 → 3 块；每块都产生一次视觉请求，但账本只记一次调用。
        aid = self.register('long.png', size=(200, 3000))
        self.assertEqual(len(self.provider.requests), 0)
        result = self.service.analyze(self.ctx, [aid], '从上到下写了什么？', call_id='vc_tiles')
        self.assertEqual(result['coverage']['blocks'], 3)
        self.assertEqual(len(self.provider.requests), 3)
        prompts = [r['body']['messages'][1]['content'][0]['text'] for r in self.provider.requests]
        self.assertTrue(all('第 %d/3 块' % (i + 1) in p for i, p in enumerate(prompts)))
        row = self.service.calls.find('vc_tiles')
        self.assertEqual(row['tiles'], 3)
        self.assertEqual(row['images'], 1)
        self.assertEqual(self.service.stats('sess-1')['calls'], 1)

    def test_multi_image_comparison_supplies_both_in_one_request(self):
        self.configure(max_images=2, allow_multi_image=True)
        a1 = self.register('a.png')
        a2 = self.register('b.png')
        result = self.service.analyze(self.ctx, [a1, a2], '这两张图有什么区别？', call_id='vc_multi')
        self.assertEqual(result['coverage']['attachments'], 2)
        self.assertEqual(result['coverage']['blocks'], 2)
        self.assertEqual(len(self.provider.requests), 1)
        content=self.provider.requests[0]['body']['messages'][1]['content']
        self.assertEqual(len([v for v in content if v['type']=='image_url']),2)
        self.assertIn(a1,content[0]['text'])
        self.assertIn(a2,content[0]['text'])

    def test_oversized_image_is_refused_before_any_outbound(self):
        self.configure(image_max_pixels=50_000)
        path = self.make_png('huge.png', size=(800, 800))
        self.assertCode('image_too_large', lambda: self.service.register_image(self.ctx, str(path)))
        self.assertEqual(len(self.provider.requests), 0)
        self.assertEqual(self.service.stats('sess-1')['calls'], 0)

    def test_list_images_is_local_only(self):
        self.register()
        listing = self.service.list_images(self.ctx)
        self.assertEqual(listing['count'], 1)
        self.assertIn('attachment_id', listing['images'][0])
        self.assertNotIn('stored_name', listing['images'][0])
        self.assertEqual(len(self.provider.requests), 0)


class VisionTransportTests(VisionTestBase):
    def test_429_never_retries_even_when_next_would_work(self):
        aid = self.register()
        self.provider.responses.append((429, {'error':'slow down'}))
        self.provider.responses.append((200, make_reply()))
        self.assertCode('vision_rate_limited',lambda:self.service.analyze(self.ctx,[aid],'看图',call_id='vc_429ok'))
        self.assertEqual(len(self.provider.requests),1)
        self.assertEqual(self.service.calls.find('vc_429ok')['state'],'error')

    def test_429_exhausted_is_one_failed_ledger_call(self):
        aid = self.register()
        self.provider.responses.append((429, {'error': 'slow down'}))
        self.provider.responses.append((429, {'error': 'slow down'}))
        self.assertCode('vision_rate_limited', lambda: self.service.analyze(
            self.ctx, [aid], '看图', call_id='vc_429bad'))
        self.assertEqual(len(self.provider.requests), 1)
        row = self.service.calls.find('vc_429bad')
        self.assertEqual(row['state'], 'error')
        self.assertEqual(row['error_code'], 'vision_rate_limited')

    def test_timeout_marks_failed_call_without_leaking(self):
        aid = self.register()
        with mock.patch.object(self.service, '_request_json',
                               side_effect=VisionError('vision_timeout', '视觉服务超时')) as patched:
            self.assertCode('vision_timeout', lambda: self.service.analyze(
                self.ctx, [aid], '看图', call_id='vc_timeout'))
        self.assertEqual(patched.call_count, 1)
        row = self.service.calls.find('vc_timeout')
        self.assertEqual(row['state'], 'error')
        self.assertEqual(row['error_code'], 'vision_timeout')

    def test_unreachable_retry_then_error(self):
        aid = self.register()
        self.provider.stop()
        self.addCleanup(lambda: None)
        self.assertCode('vision_unreachable', lambda: self.service.analyze(
            self.ctx, [aid], '看图', call_id='vc_down'))
        self.assertEqual(self.service.calls.find('vc_down')['state'], 'error')


class VisionQuotaTests(VisionTestBase):
    def test_cost_and_call_limits(self):
        self.configure(price_input_micros_per_mtok=1_000_000,
                       price_output_micros_per_mtok=2_000_000,
                       price_per_image_micros=1000,
                       cost_limit_micros=10_000)
        aid = self.register()
        self.provider.responses.append((200, make_reply(
            usage={'prompt_tokens': 100, 'completion_tokens': 50, 'total_tokens': 150})))
        result = self.service.analyze(self.ctx, [aid], '看图', call_id='vc_cost')
        # 100*1 + 50*2 + 1*1000 = 1200 micros
        self.assertEqual(result['cost_micros'], 1200)
        self.assertEqual(result['currency'], 'USD')
        self.assertEqual(self.service.stats('sess-1')['cost_micros'], 1200)

    def test_per_session_quota_blocks_second_call(self):
        self.configure(max_calls_per_session=1)
        aid = self.register()
        self.service.analyze(self.ctx, [aid], '第一次', call_id='vc_q1')
        self.assertCode('quota_session', lambda: self.service.analyze(
            self.ctx, [aid], '第二次', call_id='vc_q2'))
        self.assertEqual(len(self.provider.requests), 1)

    def test_cost_unknown_with_limit_refuses(self):
        self.configure(cost_limit_micros=100)
        aid = self.register()
        self.assertCode('cost_unknown', lambda: self.service.analyze(self.ctx, [aid], '看图'))
        self.assertEqual(len(self.provider.requests), 0)


class VisionSocketTests(VisionTestBase):
    def test_socket_round_trip_and_error_envelope(self):
        from relay import vision
        aid = self.register()
        sock = str(self.root / 'vision.sock')
        self.provider.responses.append((200, make_reply(answer='socket 回答')))
        with vision.serve_socket(sock, self.service, self.ctx):
            reply = vision.socket_request(sock, {'op': 'analyze', 'args': {
                'attachment_ids': [aid], 'question': '看图', 'call_id': 'vc_sock'}})
            self.assertTrue(reply['ok'])
            self.assertEqual(reply['result']['answer'], 'socket 回答')
            listing = vision.socket_request(sock, {'op': 'list_images'})
            self.assertEqual(listing['result']['count'], 1)
            bad = vision.socket_request(sock, {'op': 'nope'})
            self.assertFalse(bad['ok'])
            self.assertEqual(bad['error']['code'], 'invalid_request')
        self.assertFalse(os.path.exists(sock))


class VisionConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cdir = Path(tmp.name) / 'etc'
        self.cdir.mkdir()

    def cfg(self, **overrides):
        cfg = vision_config.default_config()
        cfg['enabled'] = True
        cfg['default_profile'] = 'main'
        p = copy.deepcopy(vision_config.PROFILE_DEFAULTS)
        p.update({'id': 'main', 'name': '主视觉', 'api_base_url': 'https://api.example.com',
                  'model': 'vision-model'})
        p.update(overrides)
        cfg['profiles'] = [p]
        return cfg

    def test_strict_validation_rejects_unknown_and_unsafe_urls(self):
        cfg = self.cfg()
        vision_config.validate_config(cfg)
        bad = copy.deepcopy(cfg)
        bad['extra'] = 1
        with self.assertRaises(vision_config.VisionConfigError):
            vision_config.validate_config(bad)
        for url in ('http://api.example.com', 'https://169.254.169.254', 'ftp://api.example.com'):
            bad = self.cfg(api_base_url=url)
            with self.assertRaises(vision_config.VisionConfigError):
                vision_config.validate_config(bad)
        # 环回/LAN 只有安装端白名单明确准入后才可接受
        self.assertRaises(vision_config.VisionConfigError,
                          vision_config.validate_config,
                          self.cfg(api_base_url='http://127.0.0.1:18080'))
        vision_config.write_allowlist(self.cdir, [{'protocol': 'openai', 'url': 'http://127.0.0.1:18080'}])
        allow = vision_config.load_allowlist(self.cdir)
        vision_config.validate_config(self.cfg(api_base_url='http://127.0.0.1:18080'), allow)
        self.assertEqual(vision_config.chat_url(vision_config.validate_profile(
            self.cfg(api_base_url='http://127.0.0.1:18080')['profiles'][0], allow)),
            'http://127.0.0.1:18080/v1/chat/completions')

    def test_write_only_key_and_history_never_contains_secret(self):
        secret = 'sk-' + 'a' * 24
        view = vision_config.save_config(self.cdir, self.cfg(), None,
                                         api_key=secret, api_key_profile='main')
        self.assertEqual(view['key_ready'].get('main'), True)
        self.assertNotIn(secret, json.dumps(view, ensure_ascii=False))
        self.assertNotIn(secret, (self.cdir / 'vision.json').read_text(encoding='utf-8'))
        vision_config.save_config(self.cdir, self.cfg(model='vision-model-2'), view['version'],
                                   api_key=secret, api_key_profile='main')
        hist = vision_config.history(self.cdir)
        self.assertTrue(hist)
        self.assertNotIn(secret, json.dumps(hist, ensure_ascii=False))
        # 密钥文件存在只写；读配置的公开接口不返回密钥
        self.assertEqual(vision_config.secret_for(self.cdir, view['values']['profiles'][0]), secret)
        self.assertNotIn('api_key', json.dumps(view['values'], ensure_ascii=False))

    def test_enable_disable_and_rollback(self):
        view = vision_config.save_config(self.cdir, self.cfg(), None,
                                         api_key=DEMO_VALUE,
                                         api_key_profile='main')
        before = view['version']
        view2 = vision_config.save_config(self.cdir, self.cfg(model='vision-model-2'), before)
        self.assertNotEqual(view2['version'], before)
        self.assertEqual(view2['values']['profiles'][0]['model'], 'vision-model-2')
        view3 = vision_config.rollback(self.cdir, None, view2['version'])
        self.assertEqual(view3['values']['profiles'][0]['model'], 'vision-model')
        off = vision_config.set_enabled(self.cdir, False)
        self.assertEqual(off['values']['enabled'], False)
        self.assertEqual(vision_config.set_enabled(self.cdir, True)['values']['enabled'], True)


class VisionMCPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import importlib.util
        path = Path(__file__).resolve().parents[1] / 'deploy' / 'vision_mcp.py'
        spec = importlib.util.spec_from_file_location('relay_vision_mcp_test', path)
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def test_tool_list_and_jsonrpc_handling(self):
        mod = self.mod
        transport = mock.Mock()
        server = mod.StdioMCP(transport)
        names = [t['name'] for t in mod.build_tools()]
        self.assertEqual(names, ['analyze_image', 'list_images', 'register_image'])
        init = server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                              'params': {'protocolVersion': '2025-03-26'}})
        self.assertEqual(init['result']['serverInfo']['name'], 'codex-relay-vision')
        self.assertEqual(init['result']['protocolVersion'], '2025-03-26')
        self.assertIsNone(server.handle({'jsonrpc': '2.0', 'method': 'notifications/initialized'}))
        self.assertEqual(server.handle({'jsonrpc': '2.0', 'id': 2, 'method': 'ping'})['result'], {})
        listing = server.handle({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/list'})
        self.assertEqual([t['name'] for t in listing['result']['tools']][0], 'analyze_image')
        self.assertEqual(server.handle({'jsonrpc': '2.0', 'id': 4, 'method': 'bogus'})['error']['code'],
                         -32601)

    def test_analyze_call_maps_to_socket_request(self):
        mod = self.mod
        transport = mock.Mock()
        transport.call.return_value = {'ok': True, 'result': {'answer': 'ok'}}
        server = mod.StdioMCP(transport)
        resp = server.handle({'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call',
                              'params': {'name': 'analyze_image', 'arguments': {
                                  'attachment_ids': ['img_a'], 'question': '看图', 'region': {
                                      'x': 0, 'y': 0, 'w': 10, 'h': 10}}}})
        self.assertFalse(resp['result']['isError'])
        self.assertIn('"answer":"ok"', resp['result']['content'][0]['text'])
        ident=transport.call.call_args.args[0]['args']['call_id']
        self.assertRegex(ident,'^rpc_[0-9a-f]{32}$')
        transport.call.assert_called_once_with({'op': 'analyze', 'args': {'call_id':ident,
            'attachment_ids': ['img_a'], 'question': '看图',
            'region': {'x': 0, 'y': 0, 'w': 10, 'h': 10}}})
        bad = server.handle({'jsonrpc': '2.0', 'id': 6, 'method': 'tools/call',
                             'params': {'name': 'analyze_image', 'arguments': {}}})
        self.assertTrue(bad['result']['isError'])
        self.assertIn('invalid_request', bad['result']['content'][0]['text'])


if __name__ == '__main__':
    unittest.main()
