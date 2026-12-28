"""Offline positive/negative tests for relay.resume_io; no services or env."""
import unittest
from pathlib import Path

from relay import resume_io

THREAD = '0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d'
OTHER = '1a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d'
PREFIX = '/relay-state/relay-session-pickup/home/.codex/sessions'
PATH = (f'{PREFIX}/2026/12/27/'
        f'rollout-2026-12-27T10-11-12-{THREAD}.jsonl')


_UNSET = object()


def reply(turns=_UNSET, **thread):
    value = {'id': THREAD, 'path': PATH, 'ephemeral': False,
             'turns': [{'type': 'userMessage'}, {'type': 'agentMessage'}]}
    value.update(thread)
    if turns is not _UNSET:
        value['turns'] = turns
    return {'thread': value}


class MakeParamsTest(unittest.TestCase):
    def assertCode(self, args, code):
        with self.assertRaises(ValueError) as caught:
            resume_io.make_params(*args)
        self.assertEqual(str(caught.exception), code)

    def test_returns_exact_app_server_params(self):
        self.assertEqual(resume_io.make_params(THREAD, 'gpt-5.2-codex'), {
            'threadId': THREAD,
            'model': 'gpt-5.2-codex',
            'cwd': '/work',
            'modelProvider': 'relay',
            'approvalPolicy': 'never',
            'config': {'agents': {'enabled': False}},
        })

    def test_accepts_leap_day_and_end_of_day(self):
        path = f'{PREFIX}/2024/02/29/rollout-2024-02-29T23-59-59-{THREAD}.jsonl'
        self.assertEqual(resume_io.check_reply(reply(path=path), THREAD, path), 2)

    def test_rejects_bad_thread_id(self):
        for value in (THREAD.upper(), THREAD.replace('-', ''), '0' * 36,
                      THREAD + '\n', None, 7):
            with self.subTest(value=value):
                self.assertCode((value, 'gpt-5.2-codex'), 'invalid_thread_id')

    def test_rejects_bad_model(self):
        for value in ('', '   ', None, 7, b'model'):
            with self.subTest(value=value):
                self.assertCode((THREAD, value), 'invalid_model')

    def test_rejects_bad_path(self):
        invalid = [
            PATH.replace('/relay-state/relay-session-pickup', '/relay-state/other'),
            PATH.replace('/sessions/', '/sessions//'),
            PATH.replace('/sessions/', '/sessions/../sessions/'),
            PATH.replace('/2026/12/27/', '/2026/12/26/'),
            PATH.replace('rollout-2026-12-27', 'rollout-2026-12-26'),
            PATH.replace('T10-11-12', 'T24-00-00'),
            PATH.replace('T10-11-12', 'T10-60-00'),
            f'{PREFIX}/2026/02/30/rollout-2026-02-30T10-11-12-{THREAD}.jsonl',
            PATH.replace(THREAD, OTHER),
            PATH + '\n', PATH + ' ', PATH + 'x', PATH[:-1],
            PATH.replace('.jsonl', '.json'),
            PATH.replace('rollout-', 'Rollout-'),
            PATH.replace('relay-session-pickup', 'relay-session-pickup/..'),
            PATH.replace('/home/', '/home/x/'),
            PATH.replace(PREFIX, PREFIX + '/'),
            'relative' + PATH, Path(PATH), None,
        ]
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, 'invalid_path'):
                    resume_io.check_reply(reply(path=value), THREAD, value)

    def test_error_never_echoes_input(self):
        sentinel = 'SECRET-INPUT-SENTINEL'
        with self.assertRaises(ValueError) as caught:
            resume_io.make_params(sentinel, 'm')
        self.assertEqual(str(caught.exception), 'invalid_thread_id')
        self.assertNotIn(sentinel, str(caught.exception))


class CheckReplyTest(unittest.TestCase):
    def assertCode(self, result, expected, code):
        with self.assertRaises(ValueError) as caught:
            resume_io.check_reply(result, expected, PATH)
        self.assertEqual(str(caught.exception), code)

    def test_returns_turn_count(self):
        self.assertEqual(resume_io.check_reply(reply(), THREAD, PATH), 2)

    def test_allows_extra_protocol_fields(self):
        result = reply(name='thread', status={'type': 'idle'})
        result['requestId'] = 3
        self.assertEqual(resume_io.check_reply(result, THREAD, PATH), 2)

    def test_only_the_restored_directory_is_accepted(self):
        path = PATH.replace('pickup', 'p9bx4_46')
        self.assertEqual(resume_io.check_reply(reply(path=path), THREAD, path), 2)
        self.assertCode(reply(path=path), THREAD, 'path_mismatch')

    def test_rejects_wrong_thread(self):
        for value in (reply(id=OTHER), reply(id=None), {'thread': {}}):
            with self.subTest(value=value):
                self.assertCode(value, THREAD, 'thread_mismatch')

    def test_rejects_non_false_ephemeral(self):
        for value in (True, None, 0, 'false'):
            with self.subTest(value=value):
                self.assertCode(reply(ephemeral=value), THREAD, 'ephemeral_thread')
        without = reply()
        del without['thread']['ephemeral']
        self.assertCode(without, THREAD, 'ephemeral_thread')

    def test_rejects_bad_turns(self):
        for turns in (None, 'x', {}, ()):
            with self.subTest(turns=turns):
                self.assertCode(reply(turns=turns), THREAD, 'invalid_turns')
        self.assertCode(reply(turns=[]), THREAD, 'empty_turns')
        for turns in ([None], ['x'], [[1]]):
            with self.subTest(turns=turns):
                self.assertCode(reply(turns=turns), THREAD, 'invalid_turn')

    def test_rejects_malformed_result(self):
        for result in (None, [], 'x', 1, {}, {'thread': None}, {'thread': []}):
            with self.subTest(result=result):
                self.assertCode(result, THREAD, 'invalid_result')

    def test_rejects_bad_expected_thread(self):
        self.assertCode(reply(), THREAD.upper(), 'invalid_thread_id')
        self.assertCode(reply(), None, 'invalid_thread_id')


if __name__ == '__main__':
    unittest.main()
