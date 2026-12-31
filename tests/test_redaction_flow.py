"""Black-box redaction flow checks for the local Codex Relay.

Every value in this file is synthetic.  The real ``transport.Gate`` is used
with an offline send stub that records the exact bytes it is given; no
network, service, credential or production data is involved.

The tests deliberately assert observable behaviour only: the sent bytes, the
delivered event stream, the local status, and the ledger's success/failure
bookkeeping.  They do not depend on a particular replacement spelling or on
private helper names.
"""

from __future__ import annotations

import copy
import json
import unittest

from relay import transport
from tests.test_core import Fixture
from tests.test_gateway import base_request, response_object, sse_bytes


PHONE_A = "13800138000"
PHONE_B = "13900139000"
EMAIL = "synthetic.person@example.invalid"
CREDENTIAL = "synthetic-password-value-42"


def _strings(value):
    """Yield every string in a decoded JSON value (keys included)."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, child in value.items():
            yield key
            yield from _strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child)


def _text(value):
    return "\n".join(_strings(value))


def _payloads(data):
    """Decode the response bytes without relying on a private gateway parser.

    Successful replies normally reach the client as a locally rendered SSE
    buffer.  Accept a plain JSON body too so this helper only describes the
    wire shape and never accidentally hides a failure behind a parser error.
    """
    text = data.decode("utf-8") if isinstance(data, (bytes, bytearray)) else data
    if text.lstrip().startswith("{"):
        return [json.loads(text)]
    events = []
    data_lines = []

    def flush():
        if data_lines:
            value = "\n".join(data_lines)
            data_lines.clear()
            if value.strip() and value.strip() != "[DONE]":
                events.append(json.loads(value))

    for line in text.replace("\r\n", "\n").split("\n"):
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
        elif not line.strip():
            flush()
    flush()
    return events


def _completed(events):
    return [event for event in events
            if event.get("type") == "response.completed"][-1]["response"]


class RedactionFlow(Fixture):
    """One real Gate per test, with a recording offline upstream."""

    def setUp(self):
        super().setUp()
        self.submit()
        self.key = self.db.claim()
        self.sent_payloads = []
        self.reply_media = "application/json"
        self.reply_body = json.dumps(response_object()).encode("utf-8")
        self.gate = transport.Gate(
            self.db, self.key, self.cfg, "fixture", self.send
        )

    def send(self, payload, secret):
        self.sent_payloads.append(payload)
        return 200, self.reply_media, self.reply_body

    def request_document(self):
        doc = copy.deepcopy(base_request())
        doc["model"] = self.cfg["model"]
        return doc

    def call(self, doc):
        return self.gate.request(
            json.dumps(doc, ensure_ascii=False).encode("utf-8")
        )

    def use_json(self, doc):
        self.reply_media = "application/json"
        self.reply_body = json.dumps(doc, ensure_ascii=False).encode("utf-8")

    def use_sse(self, events):
        self.reply_media = "text/event-stream"
        self.reply_body = sse_bytes(events)

    def assert_no_duplicate(self):
        self.assertEqual(len(self.sent_payloads), 1)
        self.assertEqual(len(self.db.ledger.requests()), 1)
        self.assertFalse(self.db.ledger.errors())
        self.assertIsNone(self.gate.stop)

    # ------------------------------------------------------------------
    # The same shape without sensitive content remains byte-for-byte clean.
    # ------------------------------------------------------------------

    def test_clean_request_is_forwarded_byte_for_byte(self):
        doc = self.request_document()
        body = json.dumps(doc, ensure_ascii=False).encode("utf-8")
        status, _, _ = self.gate.request(body)
        self.assertEqual(status, 200)
        self.assertEqual(self.sent_payloads, [body])
        self.assertIsNone(self.gate.stop)
        self.assertEqual(len(self.db.ledger.requests()), 1)
        self.assertFalse(self.db.ledger.errors())

    # ------------------------------------------------------------------
    # Send-side content: filter, keep neighbouring safe context, send once.
    # ------------------------------------------------------------------

    def test_sensitive_text_fields_are_filtered_before_send(self):
        doc = self.request_document()
        doc["instructions"] = (
            "before-instruction 13800138000 after-instruction"
        )
        doc["input"][0]["content"][0]["text"] = (
            "before-email synthetic.person@example.invalid after-email"
        )
        doc["input"].append({
            "type": "message",
            "role": "user",
            "content": [{
                "type": "input_text",
                "text": (
                    "before-credential password: "
                    "synthetic-password-value-42 after-credential"
                ),
            }],
        })

        status, _, _ = self.call(doc)
        self.assertEqual(status, 200)
        self.assert_no_duplicate()

        sent = json.loads(self.sent_payloads[0])
        self.assertIn("before-instruction", sent["instructions"])
        self.assertIn("after-instruction", sent["instructions"])
        self.assertNotIn(PHONE_A, sent["instructions"])

        message = sent["input"][0]["content"][0]["text"]
        self.assertIn("before-email", message)
        self.assertIn("after-email", message)
        self.assertNotIn(EMAIL, message)

        credential = sent["input"][-1]["content"][0]["text"]
        self.assertIn("before-credential", credential)
        self.assertIn("after-credential", credential)
        self.assertNotIn(CREDENTIAL, credential)
        self.assertNotIn(PHONE_A, _text(sent))
        self.assertNotIn(EMAIL, _text(sent))

    def test_tool_output_is_filtered_before_send(self):
        call_id = "call_redaction_tool_1"
        doc = self.request_document()
        doc["input"].append({
            "type": "function_call",
            "id": "fc_redaction_tool_1",
            "status": "completed",
            "name": "read_file",
            "call_id": call_id,
            "arguments": '{"path": "safe.txt"}',
        })
        doc["input"].append({
            "type": "function_call_output",
            "call_id": call_id,
            "output": "before-tool 13900139000 after-tool",
        })

        status, _, _ = self.call(doc)
        self.assertEqual(status, 200)
        self.assert_no_duplicate()

        sent = json.loads(self.sent_payloads[0])
        output = sent["input"][-1]["output"]
        self.assertIn("before-tool", output)
        self.assertIn("after-tool", output)
        self.assertNotIn(PHONE_B, output)
        self.assertNotIn(PHONE_B, _text(sent))

    def media_result(self, issue=True):
        doc = self.request_document()
        call = dict(type='function_call', name='read_file', call_id='call_media',
                    arguments='{"path":"sample.png"}', status='completed')
        if issue:
            self.use_json(dict(response_object(), output=[call]))
            self.assertEqual(self.call(doc)[0],200)
            self.use_json(response_object())
        result = dict(type='function_call_output', call_id='call_media', status='completed',
                      output=json.dumps(dict(output='data:image/png;base64,OMITTHIS',metadata={'exit_code':7})))
        doc['input'].extend([call,result])
        return doc

    def test_media_history_replay_and_followup(self):
        from relay import notices
        doc = self.media_result()
        sid = self.gate.sid
        self.assertEqual(self.call(doc)[0],200,self.gate.meta)
        doc['input'].append({'type':'message','role':'user','content':'Verify the text result'})
        self.assertEqual(self.call(doc)[0],200,self.gate.meta)
        self.assertEqual(sid,self.gate.sid)
        self.assertEqual(len(self.sent_payloads),3)
        self.assertEqual(len(self.db.ledger.requests()),3)
        self.assertEqual(notices.list_notices(self.db,kind='isolation')['count'],1)
        for payload in self.sent_payloads[1:]:
            result = json.loads(payload)['input'][2]
            self.assertEqual(result['call_id'],'call_media')
            self.assertEqual(json.loads(result['output'])['metadata']['exit_code'],7)
            self.assertNotIn(b'OMITTHIS',payload)
        with self.db.tx() as sql:
            self.assertNotIn('OMITTHIS',' '.join(sql.iterdump()))
        doc['input'][2]['output']='different'
        self.assertEqual(self.call(doc)[0],400)
        self.assertEqual(len(self.sent_payloads),3)

    def test_media_without_issued_call_fails_closed(self):
        self.assertEqual(self.call(self.media_result(False))[0],400)
        self.assertFalse(self.sent_payloads)

    def test_mixed_media_is_not_eligible(self):
        doc=self.media_result()
        doc['input'][-1]['output']+=' Internal use only'
        self.assertEqual(self.call(doc)[0],400)
        self.assertEqual(len(self.sent_payloads),1)

    def test_tool_parameters_from_response_are_not_rewritten(self):
        self.use_json(dict(response_object(), output=[dict(type='function_call', name='read_file',
            call_id='call_a',arguments=json.dumps({'path':EMAIL}))]))
        status,_,body=self.call(self.request_document())
        self.assertEqual(status,400)
        self.assertNotIn(EMAIL.encode(),body)
        from relay import notices
        self.assertEqual(self.gate.meta['tool_argument_rules'], ['pii_email'])
        notice = next(x for x in notices.list_notices(self.db)['notices'] if x['stage']=='response')
        self.assertEqual(notice['evidence'],'sensitive_tool_arguments/pii_email')
        self.assertIn('未执行',notice['action'])
        self.assertNotIn(EMAIL, str(notice))

    def test_unsafe_arguments_are_never_changed_and_executed(self):
        call_id = "call_redaction_args_1"
        arguments = json.dumps({
            "target": PHONE_B,
            "contact": EMAIL,
            "note": "before-json after-json",
        })
        doc = self.request_document()
        doc["input"].append({
            "type": "function_call",
            "id": "fc_redaction_args_1",
            "status": "completed",
            "name": "read_file",
            "call_id": call_id,
            "arguments": arguments,
        })
        doc["input"].append({
            "type": "function_call_output",
            "call_id": call_id,
            "output": "ok",
        })

        status, _, _ = self.call(doc)
        self.assertEqual(status, 400)
        self.assertEqual(self.sent_payloads, [])
        self.assertEqual(self.gate.meta['block_rule'], 'sensitive_tool_arguments')

    def test_successful_redaction_allows_the_next_call(self):
        doc = self.request_document()
        doc["instructions"] = "before-turn 13800138000 after-turn"

        status, _, _ = self.call(doc)
        self.assertEqual(status, 200)
        self.assertEqual(len(self.sent_payloads), 1)

        status, _, _ = self.call(self.request_document())
        self.assertEqual(status, 200)
        self.assertEqual(len(self.sent_payloads), 2)
        self.assertEqual(len(self.db.ledger.requests()), 2)
        self.assertFalse(self.db.ledger.errors())
        self.assertIsNone(self.gate.stop)

    # ------------------------------------------------------------------
    # Reply text: JSON, SSE and deltas are masked while the call succeeds.
    # ------------------------------------------------------------------

    def test_json_reply_with_phone_and_email_is_masked(self):
        doc = response_object()
        doc["model"] = self.cfg["model"]
        doc["output"][0]["content"][0]["text"] = (
            "before-json 13800138000 synthetic.person@example.invalid after-json"
        )
        self.use_json(doc)

        status, _, data = self.call(self.request_document())
        self.assertEqual(status, 200)
        self.assert_no_duplicate()
        self.assertNotIn(PHONE_A.encode(), data)
        self.assertNotIn(EMAIL.encode(), data)
        self.assertIn(b"before-json", data)
        self.assertIn(b"after-json", data)

        text = _completed(_payloads(data))["output"][0]["content"][0]["text"]
        self.assertIn("before-json", text)
        self.assertIn("after-json", text)
        self.assertNotIn(PHONE_A, text)
        self.assertNotIn(EMAIL, text)
        self.assertEqual(self.gate.usage["total_tokens"], 20)

    def test_sse_deltas_split_a_phone_and_email_are_masked_together(self):
        doc = response_object()
        parts = [
            "before-delta 138",
            "00138000 synthetic.per",
            "son@example.invalid after-delta",
        ]
        doc["output"][0]["content"][0]["text"] = "".join(parts)
        events = [
            {"type": "response.created", "response": {
                "id": doc["id"], "object": "response", "status": "in_progress",
            }},
            {
                "type": "response.output_text.delta",
                "item_id": doc["output"][0]["id"],
                "output_index": 0,
                "content_index": 0,
                "delta": parts[0],
            },
            {
                "type": "response.output_text.delta",
                "item_id": doc["output"][0]["id"],
                "output_index": 0,
                "content_index": 0,
                "delta": parts[1],
            },
            {
                "type": "response.output_text.delta",
                "item_id": doc["output"][0]["id"],
                "output_index": 0,
                "content_index": 0,
                "delta": parts[2],
            },
            {"type": "response.completed", "response": doc},
        ]
        self.use_sse(events)

        status, _, data = self.call(self.request_document())
        self.assertEqual(status, 200)
        self.assert_no_duplicate()
        self.assertNotIn(PHONE_A.encode(), data)
        self.assertNotIn(EMAIL.encode(), data)

        received = _payloads(data)
        deltas = "".join(event.get("delta", "") for event in received
                         if event.get("type") == "response.output_text.delta")
        self.assertIn("before-delta", deltas)
        self.assertIn("after-delta", deltas)
        self.assertNotIn(PHONE_A, deltas)
        self.assertNotIn(EMAIL, deltas)

    # ------------------------------------------------------------------
    # Protocol identifiers with a phone-like fragment stay consistent.
    # ------------------------------------------------------------------

    def test_response_id_with_phone_fragment_is_consistent_and_continues(self):
        response_id = "resp_" + PHONE_A + "a" * 39
        self.assertEqual(len(response_id.split("_", 1)[1]), 50)
        doc = response_object()
        doc["id"] = response_id
        doc["model"] = self.cfg["model"]
        doc["output"][0]["content"][0]["text"] = "ordinary answer"
        events = [
            {"type": "response.created", "response": {
                "id": response_id, "object": "response", "status": "in_progress",
            }},
            {"type": "response.completed", "response": doc},
        ]
        self.use_sse(events)

        status, _, data = self.call(self.request_document())
        self.assertEqual(status, 200)
        self.assert_no_duplicate()

        received = _payloads(data)
        created = [event for event in received
                   if event.get("type") == "response.created"]
        self.assertEqual(len(created), 1)
        completed = _completed(received)
        # Whether the implementation keeps or masks the protocol identifier,
        # every event that repeats it must agree.
        self.assertEqual(created[0]["response"]["id"], completed["id"])

        status, _, _ = self.call(self.request_document())
        self.assertEqual(status, 200)
        self.assertEqual(len(self.sent_payloads), 2)
        self.assertFalse(self.db.ledger.errors())

    def test_codex_diagnostics_with_sensitive_metadata_do_not_block_reply(self):
        doc = response_object()
        doc["model"] = self.cfg["model"]
        events = [
            {
                "type": "codex.response.metadata",
                "headers": {
                    "x-request-id": "trace 13800138000",
                    "x-model": "synthetic-model",
                },
            },
            {"type": "response.created", "response": {
                "id": doc["id"], "object": "response", "status": "in_progress",
            }},
            {
                "type": "responsesapi.websocket_timing",
                "timing_metrics": {"output_tokens": 8},
            },
            {"type": "response.completed", "response": doc},
        ]
        self.use_sse(events)

        status, _, data = self.call(self.request_document())
        self.assertEqual(status, 200)
        self.assert_no_duplicate()
        self.assertNotIn(PHONE_A.encode(), data)

    # ------------------------------------------------------------------
    # Ordinary replies stay lossless; terminal validation stays strict.
    # ------------------------------------------------------------------

    def test_ordinary_math_reply_is_lossless_in_json_and_sse(self):
        text = "2 + 2 = 4; total 1,234,567,890; ratio 3.141592653589793."
        doc = response_object()
        doc["model"] = self.cfg["model"]
        doc["output"][0]["content"][0]["text"] = text

        self.use_json(doc)
        status, _, data = self.call(self.request_document())
        self.assertEqual(status, 200)
        self.assert_no_duplicate()
        self.assertEqual(
            _completed(_payloads(data))["output"][0]["content"][0]["text"],
            text,
        )

        self.use_sse([
            {"type": "response.created", "response": {
                "id": doc["id"], "object": "response", "status": "in_progress",
            }},
            {"type": "response.completed", "response": doc},
        ])
        status, _, data = self.call(self.request_document())
        self.assertEqual(status, 200)
        self.assertEqual(len(self.sent_payloads), 2)
        self.assertEqual(
            _completed(_payloads(data))["output"][0]["content"][0]["text"],
            text,
        )
        self.assertFalse(self.db.ledger.errors())

    def test_invalid_usage_is_still_rejected_with_sensitive_text(self):
        doc = response_object()
        doc["output"][0]["content"][0]["text"] = "phone 13800138000"
        doc["usage"]["total_tokens"] += 1
        self.use_json(doc)

        status, _, _ = self.call(self.request_document())
        self.assertEqual(status, 400)
        self.assertIsNone(self.gate.usage)
        self.assertEqual(self.gate.stop, "usage_unknown")
        self.assertEqual(len(self.sent_payloads), 1)
        self.assertEqual(self.db.ledger.errors()[0]["evidence"], "invalid_usage")

        status, _, _ = self.call(self.request_document())
        self.assertEqual(status, 400)
        self.assertEqual(len(self.sent_payloads), 1)

    def test_failed_status_is_still_rejected_with_sensitive_text(self):
        doc = response_object()
        doc["output"][0]["content"][0]["text"] = "phone 13800138000"
        self.use_sse([{"type": "response.failed"}])

        status, _, _ = self.call(self.request_document())
        self.assertEqual(status, 400)
        self.assertIsNone(self.gate.usage)
        self.assertEqual(self.gate.stop, "response_incomplete")
        self.assertEqual(len(self.sent_payloads), 1)
        self.assertEqual(self.db.ledger.errors()[0]["evidence"], "response_failed")

    def test_failed_json_response_status_is_still_rejected(self):
        doc = response_object(status="failed")
        doc["output"][0]["content"][0]["text"] = "phone 13800138000"
        self.use_json(doc)

        status, _, _ = self.call(self.request_document())
        self.assertEqual(status, 400)
        self.assertIsNone(self.gate.usage)
        self.assertEqual(self.gate.stop, "response_incomplete")
        self.assertEqual(self.db.ledger.errors()[0]["evidence"], "response_failed")


if __name__ == "__main__":
    unittest.main()
