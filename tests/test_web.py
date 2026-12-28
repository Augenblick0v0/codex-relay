import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from http.server import HTTPServer
from relay import web

class ApiTests(unittest.TestCase):
    def setUp(self):
        self.server=HTTPServer(('127.0.0.1',0),web.Console)
        self.server.host='127.0.0.1:'+str(self.server.server_port)
        self.server.auth=web.Auth(b'local fixture')
        self.thread=threading.Thread(target=self.server.serve_forever,args=(.02,),daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.cookie=''
        self.origin='https://'+self.server.host

    def call(self,path,data=None,origin=None):
        client=http.client.HTTPConnection(self.server.host,timeout=3)
        headers={'X-Relay-UI':'1','Content-Type':'application/json',
                 'Origin':origin or self.origin,'Cookie':self.cookie}
        client.request('GET' if data is None else 'POST',path,None if data is None else json.dumps(data),headers)
        response=client.getresponse()
        content=response.read()
        client.close()
        return response.status,response.headers,content

    def login(self):
        status,headers,_=self.call('/api/login',{'password':'local fixture'})
        self.assertEqual(status,200)
        for bit in ['HttpOnly','Secure','SameSite=Strict']:
            self.assertIn(bit,headers['Set-Cookie'])
        self.cookie=headers['Set-Cookie'].split(';')[0]

    def test_only_static_public(self):
        self.assertEqual(self.call('/api/overview')[0],401)
        self.assertEqual(self.call('/api/config',{})[0],401)
        self.assertEqual(self.call('/../relay/web.py')[0],401)
        for path in web.ASSETS:
            code,headers,data=self.call(path)
            self.assertEqual(code,200)
            self.assertEqual(headers['Cache-Control'],'no-store')
            self.assertTrue(data)
    def test_invalid_login(self):
        for _ in range(6):
            self.assertEqual(self.call('/api/login',{'password':'wrong'})[0],401)
        self.assertEqual(self.call('/api/login',{'password':'wrong'})[0],429)
    def test_logout(self):
        self.login()
        self.assertEqual(self.call('/api/logout',{})[0],200)
        self.assertEqual(self.call('/api/overview')[0],401)
    def test_resume_task_requires_authenticated_same_origin_and_version(self):
        endpoint='/api/dashboard/retry-task'
        args={'run':'fixture','name':'A','version':3}
        with patch.object(web,'request_broker',return_value={'ok':True}) as broker:
            self.assertEqual(self.call(endpoint,args)[0],401)
            self.login()
            self.assertEqual(self.call(endpoint,args,origin='https://other.invalid')[0],403)
            self.assertEqual(self.call(endpoint)[0],404)
            broker.assert_not_called()
            self.assertEqual(self.call(endpoint,args)[0],200)
            broker.assert_called_once_with(dict(op='dash_retry_task',**args))

    def test_bad_origin(self):
        self.login()
        with patch.object(web,'request_broker') as broker:
            self.assertEqual(self.call('/api/config',{},origin='https://other.invalid')[0],403)
            broker.assert_not_called()
    def test_stale_session(self):
        self.login()
        with patch.object(web.time,'monotonic',return_value=10**15):
            self.assertFalse(self.server.auth.check('127.0.0.1',self.cookie.split('=',1)[1]))
    def test_broker_failure(self):
        self.login()
        with patch.object(web,'request_broker',side_effect=OSError('private detail')):
            status,_,body=self.call('/api/overview')
            self.assertEqual(status,503)
            self.assertNotIn(b'private detail',body)
    def test_offline_save(self):
        from relay import webstate
        self.login()
        with tempfile.TemporaryDirectory() as td,patch.object(web,'CONF',Path(td)),patch.object(web,'ROOT',Path(td)),patch.object(webstate,'_service_state',return_value='active'),patch.object(web,'request_broker',side_effect=web.operation):
            original=Path('deploy/relay.toml').read_bytes()
            (Path(td)/'relay.toml').write_bytes(original)
            state=json.loads(self.call('/api/overview')[2])
            self.assertEqual(state['state']['database'],'unavailable')
            config=state['config']
            self.assertNotIn('image',config['values'])
            config['values']['local_limit']=2
            status,_,data=self.call('/api/config',config)
            self.assertEqual(status,200)
            self.assertEqual(json.loads(data)['config']['values']['local_limit'],2)
            self.assertFalse(json.loads(data)['config']['values']['enabled'])

    def test_api_key_write_only(self):
        from relay import webstate
        self.login()
        with tempfile.TemporaryDirectory() as td,patch.object(web,'CONF',Path(td)),patch.object(web,'ROOT',Path(td)),patch.object(webstate,'_service_state',return_value='active'),patch.object(web,'request_broker',side_effect=web.operation):
            (Path(td)/'relay.toml').write_bytes(Path('deploy/relay.toml').read_bytes())
            config=json.loads(self.call('/api/overview')[2])['config']
            config['values'].update(api_base_url='https://up.example/v1',max_output_tokens=4096)
            config.update(api_key='synthetic-key-value',confirm=True)
            status,_,data=self.call('/api/config',config)
            self.assertEqual(status,200)
            self.assertNotIn(b'synthetic-key-value',data)
            overview=self.call('/api/overview')[2]
            self.assertNotIn(b'synthetic-key-value',overview)
            state=json.loads(overview)['config']
            self.assertTrue(state['key_ready'])
            self.assertEqual(state['values']['max_output_tokens'],4096)
            state.update(clear_key=True,confirm=True)
            self.assertFalse(json.loads(self.call('/api/config',state)[2])['config']['key_ready'])

    def test_empty_repository_enable_after_key_save(self):
        from relay import webstate
        self.login()

        def broker(message):
            try:
                return web.operation(message)
            except ValueError as error:
                return {'error': str(error)}

        with tempfile.TemporaryDirectory() as td, patch.object(web, 'CONF', Path(td)), patch.object(web, 'ROOT', Path(td)), patch.object(webstate, '_service_state', return_value='active'), patch.object(web, 'request_broker', side_effect=broker):
            (Path(td) / 'relay.toml').write_bytes(Path('deploy/relay.toml').read_bytes())

            # 无密钥时，空白仓库列表的启用仍被拒绝。
            state = json.loads(self.call('/api/overview')[2])['config']
            state['values'].update(enabled=True, model='test-model', public_repositories=[])
            status, _, body = self.call('/api/config', dict(state, confirm=True))
            self.assertEqual(status, 409)
            self.assertIn('密钥', json.loads(body)['error'])
            self.assertFalse(json.loads(self.call('/api/overview')[2])['config']['values']['enabled'])

            # 先保存密钥（不回显），随后不带 api_key 启用空仓库列表。
            state = json.loads(self.call('/api/overview')[2])['config']
            state['values'].update(api_base_url='https://up.example/v1', max_output_tokens=4096)
            state.update(api_key='synthetic-key-value', confirm=True)
            status, _, body = self.call('/api/config', state)
            self.assertEqual(status, 200)
            self.assertNotIn(b'synthetic-key-value', body)

            state = json.loads(self.call('/api/overview')[2])['config']
            self.assertTrue(state['key_ready'])
            key = Path(td) / 'upstream.key'
            before = key.read_bytes()
            stat_before = key.stat()
            state['values'].update(enabled=True, model='test-model', public_repositories=[])

            # 原有开关确认仍然生效。
            state['confirm'] = False
            status, _, body = self.call('/api/config', state)
            self.assertEqual(status, 409)
            self.assertIn('确认', json.loads(body)['error'])
            self.assertFalse(json.loads(self.call('/api/overview')[2])['config']['values']['enabled'])

            state['confirm'] = True
            status, _, body = self.call('/api/config', state)
            self.assertEqual(status, 200)
            self.assertNotIn(b'synthetic-key-value', body)
            config = json.loads(body)['config']
            self.assertTrue(config['values']['enabled'])
            self.assertEqual(config['values']['public_repositories'], [])
            self.assertTrue(config['key_ready'])
            self.assertEqual(config['values']['api_base_url'], 'https://up.example/v1')
            self.assertEqual(config['values']['max_output_tokens'], 4096)
            self.assertEqual(key.read_bytes(), before)
            self.assertEqual(key.stat().st_ino, stat_before.st_ino)
            self.assertEqual(key.stat().st_mtime_ns, stat_before.st_mtime_ns)
            self.assertNotIn(b'synthetic-key-value', self.call('/api/overview')[2])
