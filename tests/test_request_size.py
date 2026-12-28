"""Offline request-size acceptance tests for the text Responses entry.

The real transport.Handler is driven through an in-memory socket double and
the real transport.Gate only talks to an injected send callable.  No network
or real credentials are involved.
"""

import io
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

from relay import gateway, transport
from tests.test_core import Fixture

MIB = 1024 * 1024
READ_CHUNK = 64 * 1024


def request_body(size, items=16):
    """A valid multi-item text Responses request of exactly ``size`` bytes."""
    doc = {
        "model": "test-model",
        "instructions": "You are a coding assistant. Follow the user request.",
        "stream": True,
        "input": [
            {"type": "message", "role": "user", "content": ""}
            for _ in range(items)
        ],
    }
    base = len(json.dumps(doc, separators=(",", ":")))
    extra = size - base
    if extra < 0:
        raise ValueError(size)
    per, rest = divmod(extra, items)
    for index, item in enumerate(doc["input"]):
        item["content"] = "x" * (per + (1 if index < rest else 0))
    body = json.dumps(doc, separators=(",", ":")).encode("ascii")
    assert len(body) == size
    return body


def wire(body, declared=None):
    if declared is None:
        declared = len(body)
    head = (
        "POST /v1/responses HTTP/1.1\r\n"
        "Host: localhost\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {declared}\r\n"
        "\r\n"
    )
    return head.encode("ascii") + body


class RecordingReader(io.BytesIO):
    def __init__(self, raw):
        super().__init__(raw)
        self.read_sizes = []
        self.final_tell = None

    def read(self, size=-1):
        self.read_sizes.append(size)
        return super().read(size)

    def close(self):
        if not self.closed:
            self.final_tell = self.tell()
        super().close()


class TrickleReader(io.BytesIO):
    """Returns short reads so a single rfile.read(declared) would fail."""

    def read(self, size=-1):
        if size < 0:
            size = 4096
        return super().read(min(size, 4096))


class FakeGate:
    attempt = None

    def __init__(self):
        self.bodies = []

    def request(self, body, headers):
        self.bodies.append(body)
        return 200, "application/json", b"{}"


def invoke(raw, gate, reader_cls=RecordingReader):
    sock = MagicMock()
    reader = reader_cls(raw)
    sock.makefile.return_value = reader
    transport.Handler(sock, None, SimpleNamespace(gate=gate))
    reply = b"".join(call.args[0] for call in sock.sendall.call_args_list)
    return reply, reader


class GatewayRequestSizeTests(unittest.TestCase):
    def test_prepare_accepts_valid_multi_item_requests_at_and_above_old_caps(self):
        for size in (MIB - 1, MIB, MIB + 1, 4 * MIB, 4 * MIB + 1):
            with self.subTest(size=size):
                body = request_body(size)
                self.assertEqual(len(json.loads(body)["input"]), 16)
                self.assertEqual(gateway.prepare(body), body)

    def test_prepare_keeps_single_field_limit(self):
        doc = {
            "model": "test-model",
            "instructions": "test",
            "stream": True,
            "input": [{
                "type": "message",
                "role": "user",
                "content": "x" * (gateway._MAX_STRING_CHARS + 1),
            }],
        }
        with self.assertRaises(gateway.Blocked) as caught:
            gateway.prepare(json.dumps(doc, separators=(",", ":")).encode("ascii"))
        self.assertEqual(caught.exception.code, "too_large")

    def test_prepare_keeps_privacy_scan_for_large_requests(self):
        doc = json.loads(request_body(MIB + 1))
        doc["input"][0]["content"] += " password: synthetic"
        with self.assertRaises(gateway.Blocked) as caught:
            gateway.prepare(json.dumps(doc, separators=(",", ":")).encode("ascii"))
        self.assertEqual(caught.exception.code, "credential")


class HandlerRequestSizeTests(unittest.TestCase):
    def test_handler_accepts_bodies_at_and_above_old_caps_in_bounded_chunks(self):
        for size in (MIB - 1, MIB, MIB + 1, 4 * MIB, 4 * MIB + 1):
            with self.subTest(size=size):
                body = request_body(size)
                raw = wire(body)
                gate = FakeGate()
                reply, reader = invoke(raw, gate)
                self.assertTrue(reply.startswith(b"HTTP/1.0 200 OK\r\n"), reply[:100])
                self.assertEqual(gate.bodies, [body])
                self.assertEqual(reader.final_tell, len(raw))
                self.assertTrue(reader.read_sizes)
                self.assertLessEqual(max(reader.read_sizes), READ_CHUNK)
                self.assertNotIn(-1, reader.read_sizes)

    def test_handler_assembles_short_stream_reads(self):
        body = request_body(64 * 1024 + 123)
        gate = FakeGate()
        reply, _ = invoke(wire(body), gate, TrickleReader)
        self.assertTrue(reply.startswith(b"HTTP/1.0 200 OK\r\n"), reply[:100])
        self.assertEqual(gate.bodies, [body])

    def test_handler_rejects_missing_invalid_or_duplicate_content_length(self):
        body = b"{}"
        head = "POST /v1/responses HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
        cases = {
            "missing": (head + "\r\n").encode("ascii") + body,
            "zero": (head + "Content-Length: 0\r\n\r\n").encode("ascii") + body,
            "plus": (head + "Content-Length: +2\r\n\r\n").encode("ascii") + body,
            "underscores": (head + "Content-Length: 0_2\r\n\r\n").encode("ascii") + body,
            "negative": (head + "Content-Length: -1\r\n\r\n").encode("ascii") + body,
            "not-a-number": (head + "Content-Length: abc\r\n\r\n").encode("ascii") + body,
            "duplicate": (head + "Content-Length: 2\r\nContent-Length: 2\r\n\r\n").encode("ascii") + body,
        }
        for name, raw in cases.items():
            with self.subTest(name=name):
                gate = FakeGate()
                reply, _ = invoke(raw, gate)
                self.assertTrue(reply.startswith(b"HTTP/1.0 400"), reply[:100])
                self.assertEqual(gate.bodies, [])

    def test_handler_rejects_premature_eof(self):
        body = b'{"x": 1}'
        gate = FakeGate()
        reply, _ = invoke(wire(body, declared=len(body) + 64), gate)
        self.assertTrue(reply.startswith(b"HTTP/1.0 400"), reply[:100])
        self.assertEqual(gate.bodies, [])

    def test_handler_rejects_huge_declared_length_without_reading_or_allocating(self):
        gate = FakeGate()
        start = time.monotonic()
        reply, reader = invoke(wire(b"{}", declared=10 ** 12), gate)
        elapsed = time.monotonic() - start
        self.assertTrue(reply.startswith(b"HTTP/1.0 400"), reply[:100])
        self.assertEqual(gate.bodies, [])
        self.assertLessEqual(max(reader.read_sizes), READ_CHUNK)
        self.assertLess(elapsed, 2.0)


class RealGatewayEntryTests(Fixture):
    def setUp(self):
        super().setUp()
        self.submit()
        self.key = self.db.claim()
        self.sent = []
        self.events = (
            b"data: " + json.dumps({
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "output": [],
                    "usage": {
                        "input_tokens": 8,
                        "output_tokens": 3,
                        "total_tokens": 11,
                    },
                },
            }).encode() + b"\n\n"
        )

        def send(body, secret):
            self.sent.append(body)
            return 200, "text/event-stream", self.events

        self.gate = transport.Gate(self.db, self.key, self.cfg, "fixture", send)

    def test_large_valid_request_reaches_gate_and_still_hits_first_token_ceiling(self):
        body = request_body(4 * MIB + 1)
        self.assertGreater(len(body), self.cfg["stop_tokens"])
        reply, reader = invoke(wire(body), self.gate)
        self.assertIn(b"context_limit", reply)
        self.assertEqual(self.gate.stop, "context_limit")
        self.assertEqual(self.sent, [])
        self.assertEqual(self.db.get(self.key)["calls"], 0)

    def test_transport_padding_over_four_mib_is_not_model_context(self):
        small = request_body(4096)
        raw = b" " * (4 * MIB) + small
        reply, _ = invoke(wire(raw), self.gate)
        self.assertTrue(reply.startswith(b"HTTP/1.0 200 OK"), reply[:100])
        self.assertEqual(self.sent, [raw])
        self.assertLess(self.gate.meta["estimated_input"], 5000)
        self.assertEqual(self.gate.meta["budget_input_upper_bound"], len(raw))

    def test_large_sensitive_request_is_masked_before_context_check(self):
        doc = json.loads(request_body(MIB + 1))
        doc["input"][0]["content"] += " password: synthetic"
        body = json.dumps(doc, separators=(",", ":")).encode("ascii")
        reply, reader = invoke(wire(body), self.gate)
        self.assertIn(b"context_limit", reply)
        self.assertEqual(self.gate.stop, "context_limit")
        self.assertEqual(self.gate.meta["redactions"]["request"], {"credential": 1})
        self.assertEqual(self.sent, [])
        self.assertEqual(self.db.get(self.key)["calls"], 0)

    def test_small_valid_request_still_completes(self):
        body = json.dumps({
            "model": self.cfg["model"],
            "instructions": "test",
            "stream": True,
            "input": [{"type": "message", "role": "user", "content": "hello"}],
        }).encode()
        reply, _ = invoke(wire(body), self.gate)
        self.assertTrue(reply.startswith(b"HTTP/1.0 200 OK\r\n"), reply[:100])
        self.assertEqual(self.sent, [body])
        self.assertEqual(self.db.get(self.key)["calls"], 1)
        self.assertEqual(self.db.get(self.key)["tokens"], 8)


if __name__ == "__main__":
    unittest.main()
