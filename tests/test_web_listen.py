from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from relay.web import LAN, read_listen


class ListenTests(unittest.TestCase):
    def parse(self, content):
        with TemporaryDirectory() as td:
            p = Path(td) / 'listen.env'
            p.write_text(content)
            return read_listen(p)

    def test_only_loopback_by_default(self):
        addr, port, net = self.parse('# local\n')
        self.assertEqual((addr, port, str(net)), ('127.0.0.1', 18477, '127.0.0.1/32'))

    def test_explicit_private_subnet(self):
        addr, port, net = self.parse(
            'RELAY_WEB_BIND=10.0.0.2\nRELAY_WEB_PORT=8443\nRELAY_WEB_ALLOW=10.0.0.0/24')
        self.assertEqual((addr, port), ('10.0.0.2', 8443))
        server = LAN.__new__(LAN)
        server.network = net
        self.assertTrue(server.verify_request(None, ('10.0.0.3', 9000)))
        self.assertFalse(server.verify_request(None, ('10.0.1.3', 9000)))

    def test_reject_invalid_or_ambiguous_settings(self):
        for text in ('RELAY_WEB_BIND=0.0.0.0', 'RELAY_WEB_BIND=example.com',
                     'RELAY_WEB_PORT=443', 'RELAY_WEB_PORT=65536',
                     'RELAY_WEB_BIND=10.0.0.1', 'RELAY_WEB_ALLOW=0.0.0.0/0',
                     'RELAY_WEB_ALLOW=::1/128', 'RELAY_WEB_ALLOW=127.0.0.1/16',
                     'RELAY_WEB_PORT=8000\nRELAY_WEB_PORT=8001', 'BAD=1',
                     'RELAY_WEB_PORT=$(echo 8443)', 'RELAY_WEB_PORT=', 'broken'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.parse(text)
