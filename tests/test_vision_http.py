"""Synthetic endpoints only. Never contact a configured provider."""
import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from relay import endpoint, vision, vision_config as vc, vision_http
from tests.test_vision import MockVisionProvider


class VisionHTTPTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.conf = self.root/'config'
        self.service = vision.VisionService(self.root/'data', config_dir=self.conf)

    def profile(self, url, **fields):
        data = dict(id='p1',name='合成档案',api_base_url=url,protocol='openai',model='example',allow_http=True)
        return vc.validate_profile({**data,**fields})

    def test_normalization_without_lookup_or_implicit_permission(self):
        with patch('socket.getaddrinfo',side_effect=AssertionError):
            for base in ('http://127.0.0.1:8000','http://localhost:3000','http://10.4.3.2:11434',
                         'http://[::1]:8080','http://[fd00::1]:8080','http://192.168.2.5:3000',
                         'http://api.example.com','http://vision.lan:9000','http://ollama:11434'):
                p=self.profile(base)
                self.assertEqual(vc.chat_url(p),base+'/v1/chat/completions')
                for value in (False,1,'yes'):
                    with self.assertRaises(vc.VisionConfigError):
                        self.profile(base,allow_http=value)
            self.assertEqual(self.profile('http://api.example.com:80/v1/chat/completions/')['api_base_url'],
                             'http://api.example.com/v1')
            self.assertEqual(vc.chat_url(self.profile('http://localhost:11434/api/chat',protocol='ollama')),
                             'http://localhost:11434/api/chat')
            self.assertFalse(self.profile('https://api.example.com')['allow_http'])
            with self.assertRaises(ValueError):
                endpoint.normalize_base_url('http://api.example.com')

    def test_reject_unsafe_addresses(self):
        for name in ['169.254.169.254','[fe80::3]','[::ffff:127.0.0.1]','[::1]abc','[::]','0.0.0.0',
                     '224.0.0.1','127.1','127.0.0.1:','0x7f000001','2130706433','example.com:65536',
                     'a:b@example.com','example.com/?k=foo','example.com#x','example.com/../']:
            with self.subTest(name=name), self.assertRaises(vc.VisionConfigError):
                self.profile('http://'+name)

    def test_public_resolution_is_pinned_and_rejects_mixed_answers(self):
        def row(addr):
            return (socket.AF_INET, socket.SOCK_STREAM, 6, '', (addr,8080))
        url='http://api.example.com:8080/v1'
        with patch('socket.getaddrinfo',return_value=[row('8.8.8.8')]) as dns,patch('socket.socket') as tcp:
            conn=vision_http.VisionHTTPConnection(url,5)
            conn.connect()
            tcp.return_value.connect.assert_called_once_with(('8.8.8.8',8080))
            self.assertEqual(conn.host,'api.example.com')
            dns.assert_called_once()
            conn.close()
        for host in ('api.example.com','example.lan','localhost'):
            with patch('socket.getaddrinfo',return_value=[row('8.8.8.8'),row('10.0.0.1')]),patch('socket.socket') as tcp:
                with self.assertRaises(vision.VisionRefusal):
                    self.service._request_json(self.profile('http://'+host+':8080'),{},None)
                tcp.assert_not_called()

    def test_local_provider_sends_only_bound_key_and_does_not_redirect(self):
        fake=MockVisionProvider().start()
        self.addCleanup(fake.stop)
        p=self.profile(fake.base_url)
        cfg=dict(enabled=True,default_profile='p1',profiles=[p])
        key='synthetic-vision-credential'
        with patch('socket.getaddrinfo',side_effect=AssertionError):
            view=vc.save_config(self.conf,cfg,api_key=key,api_key_profile='p1')
            self.assertNotIn(key,json.dumps(view))
            self.assertEqual(vc.read_config(self.conf)['values'],cfg)
        secret=vc.secret_for(self.conf,p)
        with self.assertRaises(vision.VisionRefusal):
            self.service._request_json(dict(p,allow_http=False),{},secret)
        self.assertFalse(fake.requests)
        self.service._request_json(p,dict(model='simulated'),secret)
        self.assertEqual(fake.requests[0]['headers']['authorization'],'Bearer '+key)
        self.assertEqual(fake.requests[0]['path'],'/v1/chat/completions')
        fake.responses.append((302,{}))
        with self.assertRaises(vision.VisionError):
            self.service._request_json(p,{},secret)
        self.assertEqual(len(fake.requests),2)
        self.assertFalse((self.conf/'vision-lan.json').exists())
        with self.assertRaises(vc.VisionConfigError):
            vc.save_config(self.conf,dict(cfg,profiles=[self.profile('http://10.0.0.5:9900')]))
        self.assertEqual(vc.read_config(self.conf)['version'],view['version'])

    def test_anonymous_ollama_can_change_destination_without_a_key(self):
        p = self.profile('http://localhost:11434', protocol='ollama', auth='none')
        cfg = dict(enabled=True, default_profile='p1', profiles=[p])
        view = vc.save_config(self.conf, cfg)
        self.assertTrue(view['key_ready']['p1'])
        self.assertFalse(view['key_saved']['p1'])
        p['api_base_url'] = 'http://10.20.30.40:11434'
        out = vc.save_config(self.conf, cfg, view['version'], key_updates={})
        self.assertTrue(out['values']['enabled'])
        self.assertIsNone(vc.secret_for(self.conf, p))
        with self.assertRaises(vc.VisionConfigError):
            vc.save_config(self.conf, dict(cfg, profiles=[dict(p, auth='bearer')]), out['version'])

    def test_tls_failure_never_downgrades(self):
        with patch.object(endpoint,'resolve_public',side_effect=ValueError), \
                patch.object(vision_http,'VisionHTTPConnection') as http:
            with self.assertRaises(vision.VisionError):
                self.service._request_json(self.profile('https://api.example.com'),{},None)
            http.assert_not_called()
