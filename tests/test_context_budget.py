"""Context-budget regressions across a long synthetic thread.

Only temporary stores, the real transport.Gate and an in-process fake upstream
are used.  No network, container or host configuration is touched.
"""
import json
import unittest
from unittest.mock import patch

from relay import transport
from tests.test_core import Fixture


def usage_for(payload):
    """A plausible usage row: about one input token per five request bytes."""
    n = max(1, len(payload) // 5)
    return {'input_tokens': n, 'output_tokens': 20, 'total_tokens': n + 20,
            'cached_input_tokens': 0}


class ContextBudget(Fixture):
    def payload(self, messages, **extra):
        request = {'model': self.cfg['model'], 'instructions': 'synthetic context budget regression',
                   'stream': True, 'input': messages}
        request.update(extra)
        return json.dumps(request, ensure_ascii=False, separators=(',', ':')).encode()

    def sized(self, messages, size, **extra):
        """Append one user message so the encoded whole request is exactly size bytes."""
        messages.append({'type': 'message', 'role': 'user', 'content': ''})
        body = self.payload(messages, **extra)
        missing = size - len(body)
        if missing < 0:
            self.fail('target size cannot shrink a growing thread')
        messages[-1]['content'] = 'x' * missing
        body = self.payload(messages, **extra)
        self.assertEqual(len(body), size)
        return body

    def new_gate(self, send):
        self.submit()
        key = self.db.claim()
        return transport.Gate(self.db, key, self.cfg, 'synthetic', send), key

    def test_long_thread_delivers_thirty_turns_without_early_budget_events(self):
        sent = []
        usage = {}

        def send(body, secret):
            sent.append(len(body))
            usage.update(usage_for(body))
            return 200, 'text/event-stream', b'synthetic'

        gate, key = self.new_gate(send)
        self.cfg.update(handoff_at=29, stop_at=30)

        # The first eleven sizes deliberately match the recorded 30-turn replay.
        sizes = [40068, 41407, 57453, 70670, 82156, 92512, 98465, 131405,
                 143115, 174449, 190550]
        sizes += [205550 + (i - 12) * 15000 for i in range(12, 31)]
        self.assertEqual(sizes[10], 190550)
        self.assertGreater(sizes[-1], 200000)
        messages = []

        with patch.object(transport.gateway, 'finish', side_effect=lambda *_: dict(usage)):
            for turn, size in enumerate(sizes, 1):
                body = self.sized(messages, size)
                status = gate.request(body)[0]
                self.assertEqual(status, 200, (turn, size, gate.stop))
                self.assertEqual(self.db.get(key)['calls'], turn)
                approx = sent[-1] // 5
                self.assertLessEqual(abs(self.db.get(key)['tokens'] - approx), 1)
                self.assertEqual(gate.warning, turn >= 29, (turn, len(body)))
                if turn < 30:
                    self.assertIsNone(gate.stop, (turn, len(body)))
                else:
                    self.assertEqual(gate.stop, 'budget_limit')
            before = len(sent)
            self.assertEqual(gate.request(body)[0], 400)
            self.assertEqual(len(sent), before)
            self.assertEqual(self.db.get(key)['calls'], 30)

        self.assertEqual(len(sent), 30)

    def test_oversized_first_request_is_blocked_without_sending(self):
        sent = []

        def send(body, secret):
            sent.append(1)
            return 200, 'text/event-stream', b'synthetic'

        gate, key = self.new_gate(send)
        body = self.sized([], 220000)
        status, _, response = gate.request(body)
        self.assertEqual(status, 400)
        self.assertIn(b'context_limit', response)
        self.assertEqual(sent, [])
        self.assertEqual(self.db.get(key)['calls'], 0)

    def test_sudden_large_message_is_blocked_using_verified_usage(self):
        sent = []
        usage = {}

        def send(body, secret):
            sent.append(len(body))
            usage.update(usage_for(body))
            return 200, 'text/event-stream', b'synthetic'

        gate, key = self.new_gate(send)
        messages = []
        with patch.object(transport.gateway, 'finish', side_effect=lambda *_: dict(usage)):
            self.assertEqual(gate.request(self.sized(messages, 40000))[0], 200)
            before = len(sent)
            status, _, response = gate.request(self.sized(messages, 250000))
        self.assertEqual(status, 400)
        self.assertIn(b'context_limit', response)
        self.assertEqual(len(sent), before)
        self.assertEqual(self.db.get(key)['calls'], 1)

    def test_verified_usage_warning_and_hard_stop_still_apply(self):
        sent = []
        usage = {'input_tokens': 180000, 'output_tokens': 20,
                 'total_tokens': 180020, 'cached_input_tokens': 0}

        def send(body, secret):
            sent.append(1)
            return 200, 'text/event-stream', b'synthetic'

        gate, key = self.new_gate(send)
        with patch.object(transport.gateway, 'finish', side_effect=lambda *_: dict(usage)):
            self.assertEqual(gate.request(self.sized([], 4000))[0], 200)
            self.assertTrue(gate.warning)
            self.assertIsNone(gate.stop)

            usage = {'input_tokens': 200000, 'output_tokens': 20,
                     'total_tokens': 200020, 'cached_input_tokens': 0}
            self.assertEqual(gate.request(self.sized([], 4000))[0], 200)
            self.assertTrue(gate.warning)
            self.assertEqual(gate.stop, 'budget_limit')

            before = len(sent)
            self.assertEqual(gate.request(self.sized([], 4000))[0], 400)
            self.assertEqual(len(sent), before)
        self.assertEqual(self.db.get(key)['calls'], 2)

    @staticmethod
    def cost_options(cap):
        return {'task_cost_limit_micros': cap, 'price_input': 1,
                'price_cached': 1, 'price_output': 1}

    def cost_gate(self, send):
        gate, key = self.new_gate(send)
        self.cfg.update(pin={'codex_version': '0.180.0'}, max_output_tokens=1000)
        return gate, key

    def test_cost_reservation_uses_whole_request_bytes_not_context_estimate(self):
        sent = []
        usage = {}

        def send(body, secret):
            sent.append(len(body))
            usage.update(usage_for(body))
            return 200, 'text/event-stream', b'synthetic'

        gate, key = self.cost_gate(send)
        from datetime import datetime, timezone
        self.db.meta('account',dict(ok=True,authorization_status='active',effective_tier='new',
            amount_cents=10000,current_period_balance_cents=10000,balance_basis='inherited_lifetime_bound',
            observed_at=datetime.now(timezone.utc).isoformat()))
        cap = 10 ** 12
        with patch.object(transport.gateway, 'finish', side_effect=lambda *_: dict(usage)), \
             patch('relay.guard.policy', return_value=self.cost_options(cap)), \
             patch('relay.guard.live', return_value=True):
            messages = []
            body = self.sized(messages, 40000, max_output_tokens=1000)
            self.assertEqual(gate.request(body)[0], 200)
            first_attempt = gate.attempt
            self.assertEqual(gate.meta['task_reserved_micros'], len(body) + 1000)
            first_cost = json.loads(self.db.ledger.request(first_attempt)['meta'])['estimated_micros']
            self.assertIsNotNone(first_cost)

            body = self.sized(messages, 60000, max_output_tokens=1000)
            self.assertEqual(gate.request(body)[0], 200)
            self.assertEqual(gate.meta['task_reserved_micros'],
                             len(body) + 1000 + first_cost)
        self.assertEqual(len(sent), 2)

    def test_cost_cap_blocks_an_otherwise_valid_first_request(self):
        sent = []

        def send(body, secret):
            sent.append(1)
            return 200, 'text/event-stream', b'synthetic'

        gate, key = self.cost_gate(send)
        body = self.sized([], 100000, max_output_tokens=1000)
        with patch('relay.guard.policy', return_value=self.cost_options(len(body) + 999)), \
             patch('relay.guard.live', return_value=True):
            status, _, response = gate.request(body)
        self.assertEqual(status, 400)
        self.assertIn(b'task_budget_unavailable', response)
        self.assertEqual(sent, [])
        self.assertEqual(self.db.get(key)['calls'], 0)


if __name__ == '__main__':
    unittest.main()
