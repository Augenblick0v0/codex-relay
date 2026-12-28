"""Connection lifecycle boundaries between TLS setup and HTTP delivery.

These tests use the real Gate and a temporary ledger.  Only the endpoint
resolution and pinned connection factory are mocked, so no network is used.
"""
import http.client
import json
import socket
import ssl
import unittest
from unittest.mock import patch

from relay import endpoint, transport
from tests.test_core import Fixture


CREDENTIAL_SENTINEL = "gate-credential-sentinel-connection-8127"
EXCEPTION_SENTINEL = "transport-exception-sentinel-connection-8128"
BODY_SENTINEL = "request-body-sentinel-connection-8129"
REQUEST_ID = "req-connection-boundary-8130"
USAGE = {"input_tokens": 11, "output_tokens": 3, "total_tokens": 14}


class ScriptedResponse:
    """Small stand-in for http.client.HTTPResponse used by upstream()."""

    def __init__(self, *, status=200, headers=None, body=b"", read_error=None):
        self.status = status
        self.headers = {key.lower(): value for key, value in (headers or {}).items()}
        self.body = body
        self.read_error = read_error
        # upstream() inspects this on the IncompleteRead recovery path.
        self.chunked = False

    def getheader(self, name, default=None):
        return self.headers.get(name.lower(), default)

    def read(self, *args, **kwargs):
        if self.read_error is not None:
            raise self.read_error
        return self.body


class ScriptedConnection:
    """A pinned HTTPS connection double with scripted failures and counters."""

    def __init__(self, *, events=None, connect_errors=(), request_error=None,
                 getresponse_error=None, response=None):
        self.events = events
        self.connect_errors = list(connect_errors)
        self.request_error = request_error
        self.getresponse_error = getresponse_error
        self.response = response or ScriptedResponse(
            headers={"content-type": "application/json", "x-request-id": REQUEST_ID},
            body=b'{"ok": true}')
        self.connect_calls = 0
        self.request_calls = 0
        self.getresponse_calls = 0
        self.close_calls = 0
        self.requests = []

    def event(self, name):
        if self.events is not None:
            self.events.append(name)

    def connect(self):
        self.connect_calls += 1
        self.event("connect")
        if self.connect_errors:
            error = self.connect_errors.pop(0)
            if error is not None:
                raise error

    def request(self, method, path, body=None, headers=None):
        self.request_calls += 1
        self.requests.append((method, path, body, headers))
        self.event("post")
        if self.request_error is not None:
            raise self.request_error

    def getresponse(self):
        self.getresponse_calls += 1
        self.event("getresponse")
        if self.getresponse_error is not None:
            raise self.getresponse_error
        return self.response

    def close(self):
        self.close_calls += 1


class ConnectionBoundary(Fixture):
    def setUp(self):
        super().setUp()
        self.submit()
        self.gate = transport.Gate(self.db, self.db.claim(), self.cfg,
                                   CREDENTIAL_SENTINEL)

    def request(self, connection):
        payload = json.dumps(dict(
            model=self.cfg["model"],
            instructions="Connection boundary regression",
            stream=True,
            input=[dict(type="message", role="user", content=BODY_SENTINEL)],
        )).encode()
        addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "",
                      ("198.51.100.20", 443))]
        with patch.object(endpoint, "resolve_public", return_value=addresses), \
                patch.object(endpoint, "PinnedHTTPSConnection",
                             return_value=connection) as self.pinned, \
                patch.object(transport.gateway, "finish",
                             return_value=dict(USAGE)):
            return self.gate.request(payload)

    def row(self):
        return self.db.ledger.request(self.gate.attempt)

    def meta(self):
        return json.loads(self.row()["meta"])

    def assert_no_leaks(self):
        request = json.dumps(self.row(), ensure_ascii=False, default=str)
        error_table = json.dumps(self.db.ledger.errors(), ensure_ascii=False,
                                 default=str)
        for sentinel in (EXCEPTION_SENTINEL, CREDENTIAL_SENTINEL, BODY_SENTINEL):
            self.assertNotIn(sentinel, request)
            self.assertNotIn(sentinel, error_table)

    def assert_transport_error(self):
        error = self.meta().get("transport_error")
        self.assertIsInstance(error, str)
        self.assertTrue(error)

    def test_connect_precedes_before_send_and_post(self):
        events = []
        connection = ScriptedConnection(events=events)
        original_before_send = self.gate.before_send

        def before_send():
            events.append("before_send")
            return original_before_send()

        with patch.object(self.gate, "before_send", side_effect=before_send):
            result = self.request(connection)

        self.assertEqual(result[0], 200)
        self.assertEqual(connection.connect_calls, 1)
        self.assertEqual(connection.request_calls, 1)
        self.assertIn("connect", events)
        self.assertIn("before_send", events)
        self.assertIn("post", events)
        self.assertLess(events.index("connect"), events.index("before_send"))
        self.assertLess(events.index("before_send"), events.index("post"))
        self.assert_no_leaks()

    def test_transient_connect_reset_retries_once_then_single_verified_post(self):
        connection = ScriptedConnection(
            connect_errors=[ConnectionResetError(EXCEPTION_SENTINEL)])
        result = self.request(connection)

        self.assertEqual(result[0], 200)
        self.assertEqual(connection.connect_calls, 2)
        self.assertEqual(self.pinned.call_count, 2)
        self.assertEqual(connection.request_calls, 1)
        rows = self.db.ledger.requests()
        self.assertEqual(len(rows), 1)
        record = rows[0]
        meta = json.loads(record["meta"])
        self.assertEqual(meta.get("connect_attempts"), 2)
        self.assertEqual(record["sent"], 1)
        self.assertEqual(record["usage_verified"], 1)
        self.assertEqual(record["terminal"], "complete")
        self.assertEqual(record["local_status"], 200)
        self.assert_no_leaks()

    def test_two_connect_oserrors_are_unsent_connect_failure(self):
        connection = ScriptedConnection(connect_errors=[
            OSError(EXCEPTION_SENTINEL + "-one"),
            OSError(EXCEPTION_SENTINEL + "-two"),
        ])
        result = self.request(connection)

        self.assertEqual(connection.connect_calls, 2)
        self.assertEqual(connection.request_calls, 0)
        record = self.row()
        meta = json.loads(record["meta"])
        self.assertEqual(record["sent"], 0)
        self.assertEqual(meta.get("transport_phase"), "connect")
        self.assert_transport_error()
        self.assertNotEqual(result[0], 200)
        self.assertTrue(self.db.ledger.errors())
        self.assert_no_leaks()

    def test_certificate_verification_error_is_not_retried(self):
        connection = ScriptedConnection(
            connect_errors=[ssl.SSLCertVerificationError(EXCEPTION_SENTINEL)])
        result = self.request(connection)

        self.assertEqual(connection.connect_calls, 1)
        self.assertEqual(connection.request_calls, 0)
        record = self.row()
        meta = json.loads(record["meta"])
        self.assertEqual(record["sent"], 0)
        self.assertEqual(meta.get("transport_phase"), "connect")
        self.assert_transport_error()
        self.assertNotEqual(result[0], 200)
        self.assertTrue(self.db.ledger.errors())
        self.assert_no_leaks()

    def test_broken_pipe_on_request_is_not_retried(self):
        connection = ScriptedConnection(
            request_error=BrokenPipeError(EXCEPTION_SENTINEL))
        result = self.request(connection)

        self.assertEqual(connection.connect_calls, 1)
        self.assertEqual(connection.request_calls, 1)
        self.assertEqual(connection.getresponse_calls, 0)
        record = self.row()
        meta = json.loads(record["meta"])
        self.assertEqual(record["sent"], 1)
        self.assertEqual(meta.get("transport_phase"), "write")
        self.assert_transport_error()
        self.assertEqual(len(self.db.ledger.requests()), 1)
        self.assertNotEqual(result[0], 200)
        self.assertTrue(self.db.ledger.errors())
        self.assert_no_leaks()

    def test_remote_disconnected_on_getresponse_is_not_retried(self):
        connection = ScriptedConnection(
            getresponse_error=http.client.RemoteDisconnected(EXCEPTION_SENTINEL))
        result = self.request(connection)

        self.assertEqual(connection.connect_calls, 1)
        self.assertEqual(connection.request_calls, 1)
        self.assertEqual(connection.getresponse_calls, 1)
        record = self.row()
        meta = json.loads(record["meta"])
        self.assertEqual(record["sent"], 1)
        self.assertEqual(meta.get("transport_phase"), "headers")
        self.assert_transport_error()
        self.assertEqual(len(self.db.ledger.requests()), 1)
        self.assertNotEqual(result[0], 200)
        self.assertTrue(self.db.ledger.errors())
        self.assert_no_leaks()

    def test_incomplete_read_after_status_200_keeps_evidence_without_resend(self):
        response = ScriptedResponse(
            status=200,
            headers={"content-type": "application/json",
                     "x-request-id": REQUEST_ID},
            read_error=http.client.IncompleteRead(
                EXCEPTION_SENTINEL.encode("utf-8")),
        )
        connection = ScriptedConnection(response=response)
        result = self.request(connection)

        self.assertEqual(connection.connect_calls, 1)
        self.assertEqual(connection.request_calls, 1)
        record = self.row()
        meta = json.loads(record["meta"])
        self.assertEqual(record["upstream_status"], 200)
        self.assertEqual(record["upstream_request_id"], REQUEST_ID)
        self.assertEqual(meta.get("transport_phase"), "body")
        self.assert_transport_error()
        self.assertEqual(len(self.db.ledger.requests()), 1)
        self.assertFalse([event for event in self.db.ledger.events(
            request_id=self.gate.attempt) if event["kind"] == "model_reply"])
        self.assertNotEqual(result[0], 200)
        self.assertTrue(self.db.ledger.errors())
        self.assert_no_leaks()

    def test_timeout_during_body_read_does_not_resend(self):
        response = ScriptedResponse(
            status=200,
            headers={"content-type": "application/json",
                     "x-request-id": REQUEST_ID},
            read_error=TimeoutError(EXCEPTION_SENTINEL),
        )
        connection = ScriptedConnection(response=response)
        result = self.request(connection)

        self.assertEqual(connection.connect_calls, 1)
        self.assertEqual(connection.request_calls, 1)
        record = self.row()
        meta = json.loads(record["meta"])
        self.assertEqual(record["upstream_status"], 200)
        self.assertEqual(record["upstream_request_id"], REQUEST_ID)
        self.assertEqual(meta.get("transport_phase"), "body")
        self.assert_transport_error()
        self.assertEqual(len(self.db.ledger.requests()), 1)
        self.assertFalse([event for event in self.db.ledger.events(
            request_id=self.gate.attempt) if event["kind"] == "model_reply"])
        self.assertNotEqual(result[0], 200)
        self.assertTrue(self.db.ledger.errors())
        self.assert_no_leaks()


if __name__ == "__main__":
    unittest.main()
