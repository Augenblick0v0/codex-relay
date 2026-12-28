"""Fixed 403 rejection-category regression for diagnostics.classify."""
import json
import unittest

from relay import diagnostics


KNOWN_REJECTIONS = ('unsupported_client', 'account_suspended', 'invalid_api_key')
ECHO_PREFIX = 'PRIVATE_UPSTREAM_TEXT_'


def _dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


class RejectionCategories(unittest.TestCase):
    def test_structured_403_rejection_codes(self):
        for code in KNOWN_REJECTIONS:
            with self.subTest(code=code):
                body = json.dumps({
                    'error': {
                        'code': code,
                        'message': ECHO_PREFIX + 'message_' + code,
                        'type': ECHO_PREFIX + 'type',
                    },
                    'input': ECHO_PREFIX + 'request_content',
                    'instructions': ECHO_PREFIX + 'instructions',
                }).encode('utf-8')
                result = diagnostics.classify(403, body)
                self.assertEqual(result['code'], code)
                self.assertEqual(result['confidence'], 'structured')
                self.assertEqual(result['meta']['scope'], 'destination')
                self.assertNotIn(ECHO_PREFIX, _dump(result))

    def test_unknown_private_code_is_not_echoed(self):
        body = json.dumps({
            'error': {'code': 'PRIVATE_CODE_SENTINEL', 'message': 'PRIVATE_MESSAGE_SENTINEL'},
            'input': 'REQUEST_CONTENT_SENTINEL',
        }).encode('utf-8')
        result = diagnostics.classify(403, body)
        self.assertEqual(result['code'], 'http_403')
        self.assertNotIn('SENTINEL', _dump(result))

    def test_empty_and_malformed_bodies_are_http_403(self):
        bodies = (b'', b'{', b'null', b'[]', b'{"error":null}', b'\xff\xfe',
                  b'{"error":{"code":123}}')
        for body in bodies:
            with self.subTest(body=body):
                result = diagnostics.classify(403, body)
                self.assertEqual(result['code'], 'http_403')
